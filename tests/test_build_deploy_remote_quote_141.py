"""#141: build-deploy.yml 远端命令单引号注入 runner 侧白名单校验。

直接抽取 `.github/workflows/build-deploy.yml` deploy step 的真实 bash 片段，
通过假 ssh/scp 在子进程里执行，断言：
1. 任意远端单引号插值含 `'`、`\\` 或 `[[:cntrl:]]` 时在首次 ssh/scp 之前失败；
2. 合法输入原样通过，并断言实际送进假 ssh 的 argv 原始字节；
3. 所有 `'${...}'` 远端插值全部纳入校验，且规则已写入 workflow 头注释。
"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

import pytest

from test_deferred_deploy_workflow import (
    _deploy_env,
    _seed_ci_templates_scripts,
)
from test_workflow_contract import WORKFLOW, _load, _step_by_id


def _write_recording_transport_fakes(tmp_path: Path) -> Path:
    log_dir = tmp_path / "transport"
    log_dir.mkdir()

    scp = tmp_path / "scp"
    scp.write_text(
        f"""#!/bin/bash
n=0
[ -f '{log_dir}/scp.count' ] && n=$(cat '{log_dir}/scp.count')
n=$((n + 1))
printf '%s\\n' "$n" > '{log_dir}/scp.count'
printf '%s\\0' "$@" > '{log_dir}/scp.'"$n"'.argv'
exit 0
"""
    )
    scp.chmod(0o755)

    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"""#!/bin/bash
n=0
[ -f '{log_dir}/ssh.count' ] && n=$(cat '{log_dir}/ssh.count')
n=$((n + 1))
printf '%s\\n' "$n" > '{log_dir}/ssh.count'
printf '%s\\0' "$@" > '{log_dir}/ssh.'"$n"'.argv'
joined="$*"
if [[ "$joined" == *mktemp* ]]; then
  printf '%s\\n' "${{MOCK_MKTEMP_OUTPUT:-/tmp/d3-converge/bin/.converge.TESTTMP}}"
  exit 0
fi
if [[ "$joined" == *bash* ]]; then
  printf '%s\\n' "${{MOCK_REMOTE_OUTPUT-}}"
  exit "${{MOCK_REMOTE_RC:-0}}"
fi
exit 0
"""
    )
    ssh.chmod(0o755)
    return log_dir


def _read_argv_calls(log_dir: Path, kind: str) -> list[list[bytes]]:
    count_file = log_dir / f"{kind}.count"
    if not count_file.exists():
        return []
    count = int(count_file.read_text().strip() or "0")
    calls: list[list[bytes]] = []
    for n in range(1, count + 1):
        raw = (log_dir / f"{kind}.{n}.argv").read_bytes()
        calls.append(raw.rstrip(b"\0").split(b"\0") if raw else [])
    return calls


def _run_deploy_step(tmp_path: Path, extra: dict[str, str] | None = None):
    deploy = _step_by_id(_load()[0], "deploy")
    _seed_ci_templates_scripts(tmp_path)
    log_dir = _write_recording_transport_fakes(tmp_path)
    output = tmp_path / "github-output"
    summary = tmp_path / "github-step-summary"
    env = _deploy_env(tmp_path, output, extra) | {
        "GITHUB_STEP_SUMMARY": str(summary),
        "DEFERRED_DEPLOY": "false",
        "NOTIFY_ON_SUCCESS": "false",
        "D3_REPO": "zlxlabs/ci-templates",
        "D3_RUN_URL": "https://github.com/zlxlabs/ci-templates/actions/runs/4411",
    }
    if extra:
        env.update(extra)
    completed = subprocess.run(
        ["bash", "-c", deploy["run"]],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    return completed, log_dir


def _assert_rejected_before_ssh(
    completed: subprocess.CompletedProcess, log_dir: Path, field: str
) -> None:
    out = completed.stdout + completed.stderr
    assert completed.returncode != 0, out
    assert f"::error::invalid {field}" in out.splitlines(), out
    assert not (log_dir / "ssh.count").exists(), _read_argv_calls(log_dir, "ssh")
    assert not (log_dir / "scp.count").exists(), _read_argv_calls(log_dir, "scp")


def test_deploy_dir_single_quote_injection_rejected_before_ssh(tmp_path):
    """约束 1: DEPLOY_DIR 含单引号注入载荷时在 runner 侧拒绝，假 ssh 零调用。"""
    payload = "/opt/app'; echo PWNED_DIR; echo '"
    completed, log_dir = _run_deploy_step(tmp_path, {"DEPLOY_DIR": payload})

    _assert_rejected_before_ssh(completed, log_dir, "DEPLOY_DIR")
    assert "PWNED_DIR" not in (completed.stdout + completed.stderr)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("HEALTHCHECK_URL", "http://127.0.0.1:8080/health?x=';echo PWN;'"),
        ("HEALTHCHECK_URL", "http://127.0.0.1:8080/health\necho PWN"),
        ("ONESHOT_SERVICES", r"migrate\evil"),
        ("BUSY_LOCK_FILE", "/opt/demo/.deploy-state/busy\t.lock"),
        ("GIT_SHA", "abc1234\rdef5678"),
    ],
    ids=[
        "healthcheck_url-single-quote",
        "healthcheck_url-newline",
        "oneshot_services-backslash",
        "busy_lock_file-tab",
        "git_sha-cr",
    ],
)
def test_rejected_characters_single_quote_newline_backslash_and_cntrl(
    tmp_path, field, bad_value
):
    """约束 2: 单引号、换行、反斜杠及控制字符均在首次 ssh 之前被拒。"""
    completed, log_dir = _run_deploy_step(tmp_path, {field: bad_value})

    _assert_rejected_before_ssh(completed, log_dir, field)


@pytest.mark.parametrize(
    ("env_overrides", "expected_field"),
    [
        ({"IMAGE_NAME": "demo'pwn"}, "IMAGE_NAME"),
        ({"ACR_REGISTRY": "reg.example'pwn"}, "ACR_IMAGE"),
        ({"ACR_NAMESPACE": "ns\\pwn"}, "ACR_IMAGE"),
        ({"LOCAL_REGISTRY": "local.example:5001'pwn"}, "LOCAL_IMAGE"),
        ({"HEALTHCHECK_EXPECT_STATUS": "200'"}, "HEALTHCHECK_EXPECT_STATUS"),
        ({"HEALTHCHECK_RETRIES": "5\n1"}, "HEALTHCHECK_RETRIES"),
        ({"HEALTHCHECK_INTERVAL": "3\\1"}, "HEALTHCHECK_INTERVAL"),
        ({"HEALTHCHECK_WARMUP": "10'"}, "HEALTHCHECK_WARMUP"),
        ({"ROLLBACK_SAFETY": "safe'; pwn"}, "rollback_safety"),
        ({"BUSY_LOCK_TIMEOUT": "600'"}, "BUSY_LOCK_TIMEOUT"),
        ({"GITHUB_RUN_ID": "4411'pwn"}, "GITHUB_RUN_ID"),
        ({"GITHUB_RUN_ATTEMPT": "1'pwn"}, "GITHUB_RUN_ATTEMPT"),
        ({"DEFERRED_DEPLOY": "true", "GITHUB_RUN_NUMBER": "131'pwn"}, "GITHUB_RUN_NUMBER"),
        ({"DEFERRED_DEPLOY": "true", "D3_RUN_URL": "https://example.test/run/1'pwn"}, "D3_RUN_URL"),
        ({"DEFERRED_DEPLOY": "true", "D3_REPO": "zlxlabs/demo'pwn"}, "D3_REPO"),
        ({"DEFERRED_DEPLOY": "true", "NOTIFY_ON_SUCCESS": "true'pwn"}, "NOTIFY_ON_SUCCESS"),
    ],
)
def test_all_other_remote_fields_and_deferred_values_rejected_before_ssh(
    tmp_path, env_overrides, expected_field
):
    """拼接字段（ACR_IMAGE/LOCAL_IMAGE）与 deferred D3_* 各值均在首次 ssh 前拦截。"""
    completed, log_dir = _run_deploy_step(tmp_path, env_overrides)

    _assert_rejected_before_ssh(completed, log_dir, expected_field)


def test_converge_tmp_from_remote_mktemp_rejected_before_chmod_ssh(tmp_path):
    """deferred 分支远端 mktemp 返回值在插进 '${converge_tmp}' 前同样被校验。"""
    completed, log_dir = _run_deploy_step(
        tmp_path,
        {
            "DEFERRED_DEPLOY": "true",
            "MOCK_MKTEMP_OUTPUT": "/tmp/d3-converge/bin/.converge.bad';echo PWN",
        },
    )
    out = completed.stdout + completed.stderr
    assert completed.returncode != 0, out
    assert "::error::invalid converge_tmp" in out.splitlines(), out
    ssh_cmds = [b" ".join(argv) for argv in _read_argv_calls(log_dir, "ssh")]
    assert not any(b"chmod 0700" in cmd for cmd in ssh_cmds), ssh_cmds
    scp_cmds = [b" ".join(argv) for argv in _read_argv_calls(log_dir, "scp")]
    assert not any(b"converge.sh" in cmd for cmd in scp_cmds), scp_cmds


def test_valid_inputs_pass_and_reach_ssh_argv_verbatim_while_quoted_variant_fails(
    tmp_path,
):
    """约束 3: 合法输入通过校验且原值逐字节进入 ssh argv；同字段加单引号即被拒。"""
    valid_url = "http://127.0.0.1:8080/health?a=1&b=2"
    valid_dir = "/opt/my-app_1.2"
    valid_oneshot = "migrate seed"
    valid_local_reg = "registry.internal:5001"

    completed, log_dir = _run_deploy_step(
        tmp_path / "valid-immediate",
        {
            "HEALTHCHECK_URL": valid_url,
            "DEPLOY_DIR": valid_dir,
            "ONESHOT_SERVICES": valid_oneshot,
            "LOCAL_REGISTRY": valid_local_reg,
        },
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    ssh_calls = _read_argv_calls(log_dir, "ssh")
    deploy_cmds = [argv[-1] for argv in ssh_calls if b"IMAGE_NAME=" in argv[-1]]
    assert len(deploy_cmds) == 1, ssh_calls
    remote_cmd = deploy_cmds[0]
    assert f"HEALTHCHECK_URL='{valid_url}'".encode() in remote_cmd
    assert f"DEPLOY_DIR='{valid_dir}'".encode() in remote_cmd
    assert f"ONESHOT_SERVICES='{valid_oneshot}'".encode() in remote_cmd
    assert f"LOCAL_IMAGE='{valid_local_reg}/namespace/demo'".encode() in remote_cmd

    valid_run_url = "https://github.com/zlxlabs/demo/actions/runs/4411?a=1&b=2"
    deferred_ok, deferred_log = _run_deploy_step(
        tmp_path / "valid-deferred",
        {
            "DEFERRED_DEPLOY": "true",
            "HEALTHCHECK_URL": valid_url,
            "DEPLOY_DIR": valid_dir,
            "D3_RUN_URL": valid_run_url,
        },
    )
    assert deferred_ok.returncode == 0, deferred_ok.stdout + deferred_ok.stderr
    deferred_cmds = [
        argv[-1]
        for argv in _read_argv_calls(deferred_log, "ssh")
        if b"INTENT_FILE_ENABLED=true" in argv[-1]
    ]
    assert len(deferred_cmds) == 1
    assert f"HEALTHCHECK_URL='{valid_url}'".encode() in deferred_cmds[0]
    assert f"DEPLOY_DIR='{valid_dir}'".encode() in deferred_cmds[0]
    assert f"D3_RUN_URL='{valid_run_url}'".encode() in deferred_cmds[0]

    rejected, rejected_log = _run_deploy_step(
        tmp_path / "quoted-variant",
        {"HEALTHCHECK_URL": valid_url + "'", "DEPLOY_DIR": valid_dir},
    )
    _assert_rejected_before_ssh(rejected, rejected_log, "HEALTHCHECK_URL")


def test_every_remote_single_quoted_interpolation_is_validated_and_documented():
    """静态闭环: deploy step 中所有 `'${VAR}'` 远端插值都经校验，且规则写入头注释。"""
    text = WORKFLOW.read_text()
    header = text[: text.index("\nname:")]
    assert "[[:cntrl:]]" in header and "single quote" in header.lower()

    deploy_run = _step_by_id(_load()[0], "deploy")["run"]
    interpolated = {
        m.group(1)
        for line in deploy_run.splitlines()
        if not line.lstrip().startswith("#")
        for m in re.finditer(r"'[^'\n]*\$\{([A-Za-z_][A-Za-z0-9_]*)\}[^'\n]*'", line)
    }
    assert interpolated, "expected remote single-quoted interpolations in deploy step"
    assert {"REMOTE_DIR", "REMOTE_SCRIPT", "REMOTE_INTENT", "converge_tmp"} <= interpolated

    loop_match = re.search(
        r"for field in \\\n(?P<fields>(?:\s+[A-Za-z0-9_]+(?: \\|; do)\n)+)"
        r"\s+reject_unsafe_remote_value \"\$field\" \"\$\{!field-\}\"",
        deploy_run,
    )
    assert loop_match is not None, "pre-ssh reject_unsafe_remote_value loop missing"
    validated = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", loop_match.group("fields"))) - {"do"}
    for m in re.finditer(r"reject_unsafe_remote_value\s+([A-Za-z_][A-Za-z0-9_]*)\s+", deploy_run):
        validated.add(m.group(1))

    missing = interpolated - validated
    assert not missing, f"unvalidated remote single-quoted fields: {sorted(missing)}"
    assert deploy_run.index("reject_unsafe_remote_value()") < deploy_run.index("deploy_once()")
    assert loop_match.end() < deploy_run.index("deploy_once()")
