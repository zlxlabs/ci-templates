"""单镜像部署车道的失败文案与取证外泄(#140 #146 #147 #152)。

这里的断言都在真实子进程里跑:要么直接执行 `scripts/*.sh`(假 docker/curl 夹具),
要么执行从 `build-deploy.yml` 的 deploy step 里抽出来的 bash 片段。
stdout 是"远端脚本 → workflow → 公开 Actions 日志"的序列化边界,所以断言的是
脚本实际输出的字节,不是源码里的字符串。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from test_deferred_deploy_workflow import (
    _deploy_env,
    _seed_ci_templates_scripts,
    _write_transport_fakes,
)
from test_deferred_deploy_workflow import _transport_records
from test_release_deploy import (
    base as release_base,
    mock_curl as release_mock_curl,
    run as release_run,
)
from test_pull_and_deploy import (
    _base_env,
    _mock_curl_sequence,
    _mock_docker_evidence,
    _run,
    _write_exec,
)
from test_workflow_contract import _load, _step_by_id


def _receipt(outcome: str, *, probe_status: str = "failed") -> str:
    """按 write_deploy_result 的字段拼一条真实格式的回执,作为远端输出。"""
    receipt = {
        "schema_version": 1,
        "deploy_id": "ct147",
        "git_sha": "abc1234",
        "tag": "abc1234",
        "image_id": "sha256:image",
        "image_digest": "sha256:digest",
        "image_source": "acr",
        "outcome": outcome,
        "probe": {
            "status": probe_status,
            "final_code": "500",
            "attempts": 2,
            "elapsed_s": 1,
        },
        "finished_at": "2026-12-13T00:00:00Z",
    }
    return "[deploy][evidence] result-json: " + json.dumps(receipt)


def _run_deploy_step(tmp_path: Path, extra: dict | None = None):
    """执行 deploy step 的完整 run 脚本(含重试与退出码分流)。"""
    deploy = _step_by_id(_load()[0], "deploy")
    _seed_ci_templates_scripts(tmp_path)
    _write_transport_fakes(tmp_path)
    output = tmp_path / "github-output"
    summary = tmp_path / "step-summary"
    env = _deploy_env(tmp_path, output, extra) | {"GITHUB_STEP_SUMMARY": str(summary)}
    completed = subprocess.run(
        ["bash", "-c", deploy["run"]],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    return completed


def _combined(completed: subprocess.CompletedProcess) -> str:
    return completed.stdout + completed.stderr


# --- #147: rc=1 不许一律说"已按探针门自动回滚" -------------------------------


def test_rc1_forward_failure_without_prev_good_says_no_rollback(tmp_path):
    """首次部署 compose 失败:回执 outcome=deploy_failed,文案不许说已回滚。"""
    completed = _run_deploy_step(
        tmp_path,
        {
            "MOCK_REMOTE_OUTPUT": _receipt("deploy_failed"),
            "MOCK_REMOTE_RC": "1",
        },
    )
    out = _combined(completed)

    assert completed.returncode == 1, out
    assert "已回滚" not in out, out
    assert "未执行回滚" in out, out


def test_rc1_with_successful_rollback_still_says_rolled_back(tmp_path):
    """回滚探针通过:回执 outcome=rolled_back,文案保留"已回滚"。"""
    completed = _run_deploy_step(
        tmp_path,
        {
            "MOCK_REMOTE_OUTPUT": _receipt("rolled_back"),
            "MOCK_REMOTE_RC": "1",
        },
    )
    out = _combined(completed)

    assert completed.returncode == 1, out
    assert "已按探针门自动回滚" in out, out
    assert "未执行回滚" not in out, out


def test_rc1_early_exit_without_receipt_says_production_untouched(tmp_path):
    """BUSY_LOCK_TIMEOUT 非法、锁失败这类早退没有回执:文案说"生产未改"。"""
    completed = _run_deploy_step(
        tmp_path,
        {
            "MOCK_REMOTE_OUTPUT": "BUSY_LOCK_TIMEOUT must be a positive integer, got: 0",
            "MOCK_REMOTE_RC": "1",
        },
    )
    out = _combined(completed)

    assert completed.returncode == 1, out
    assert "已回滚" not in out, out
    assert "部署未开始" in out, out
    assert "生产未改" in out, out


def test_workflow_reports_prepull_failure_as_untouched_production(tmp_path):
    """workflow 为预拉取失败码配了独立文案,不复用"已回滚"。"""
    completed = _run_deploy_step(
        tmp_path,
        {
            "MOCK_REMOTE_OUTPUT": "pull attempt 1/1 failed",
            "MOCK_REMOTE_RC": "8",
        },
    )
    out = _combined(completed)

    assert completed.returncode == 8, out
    assert "已回滚" not in out, out
    assert "拉取失败" in out, out


# --- #146: 延期部署的 converges 活性不能只看 timer ---------------------------

CONVERGE_TIMER = "d3-converge.timer"
CONVERGE_SERVICE = "d3-converge.service"


def _write_systemctl_fake(mock_dir: Path) -> None:
    log = mock_dir / "systemctl.log"
    (mock_dir / "systemctl").write_text(
        f"""#!/bin/bash
printf '%s\\n' "$*" >> "{log}"
case "$1" in
  is-active) exit "${{TIMER_RC:-0}}" ;;
  show)
    case "$*" in
      *ExecMainExitTimestampMonotonic*) printf '%s\\n' "${{EXEC_MAIN_EXIT_US-1700000000000000}}" ;;
      *) printf '%s\\n' "${{SERVICE_RESULT:-success}}" ;;
    esac
    exit 0
    ;;
esac
exit 1
"""
    )
    (mock_dir / "systemctl").chmod(0o755)


def _converge_fragment(tmp_path: Path) -> str:
    """从 deploy step 真实发出的 ssh 命令字节里切出 converge 判定片段。"""
    completed = _run_deploy_step(
        tmp_path,
        {
            "DEFERRED_DEPLOY": "true",
            "FEISHU_CI_WEBHOOK": "",
            "NOTIFY_ON_SUCCESS": "false",
            "D3_REPO": "zlxlabs/ci-templates",
            "D3_RUN_URL": "https://example.test/run/1",
            "MOCK_REMOTE_OUTPUT": "[deploy][evidence] converge: inactive",
            "MOCK_REMOTE_RC": "3",
        },
    )
    assert completed.returncode == 3, _combined(completed)
    commands = [
        argv.splitlines()[-1]
        for argv, _ in _transport_records(tmp_path, "ssh")
        if "systemctl" in argv
    ]
    assert len(commands) == 1, commands
    command = commands[0]
    # 从第一条 systemctl 调用所在的那一段（`; ` 分隔）切起:这样无论实现把
    # 取值放在 if 里还是先赋给变量,取到的都是真正发到远端的字节。
    start = command.rfind("; ", 0, command.index("systemctl")) + len("; ")
    end = command.index("rm -rf --", start)
    return command[start:end].rstrip().rstrip(";")


def _run_converge_fragment(tmp_path: Path, fragment: str, **env_extra) -> tuple[str, str]:
    mock_dir = tmp_path / "systemctl-bin"
    mock_dir.mkdir()
    _write_systemctl_fake(mock_dir)
    env = os.environ | {"PATH": f"{mock_dir}:{os.environ['PATH']}"} | env_extra
    completed = subprocess.run(
        ["bash", "-c", fragment], text=True, capture_output=True, env=env, check=False
    )
    out = _combined(completed)
    assert completed.returncode == 0, out
    return out.strip(), (mock_dir / "systemctl.log").read_text()


@pytest.mark.parametrize(
    ("timer_rc", "service_result", "exec_main_exit_us", "expected"),
    [
        ("0", "success", "1700000000000000", "[deploy][evidence] converge: active"),
        ("0", "failed", "1700000000000000", "[deploy][evidence] converge: inactive"),
        ("1", "success", "1700000000000000", "[deploy][evidence] converge: inactive"),
        # systemd 对从未跑过的 service 报 Result=success、ExecMainExitTimestampMonotonic=0,
        # 光看这两项会把「一次都没收敛过」说成 active。
        ("0", "success", "0", "[deploy][evidence] converge: inactive"),
        ("0", "success", "", "[deploy][evidence] converge: inactive"),
    ],
    ids=[
        "timer-and-service-ok",
        "timer-ok-service-failed",
        "timer-inactive",
        "service-never-ran",
        "service-run-timestamp-empty",
    ],
)
def test_converge_is_active_only_when_timer_and_service_both_prove_it(
    tmp_path, timer_rc, service_result, exec_main_exit_us, expected
):
    """timer 只是"会不会被拉起";service 的 Result 才是"上一轮收敛成没成"。

    只看 timer 会漏掉"timer 在转,但每轮收敛都失败"的现场,把延期部署报成
    "会自动收敛,不用管",这正是 #146。
    """
    fragment = _converge_fragment(tmp_path)
    out, systemctl_log = _run_converge_fragment(
        tmp_path,
        fragment,
        TIMER_RC=timer_rc,
        SERVICE_RESULT=service_result,
        EXEC_MAIN_EXIT_US=exec_main_exit_us,
    )

    assert out == expected, out
    assert CONVERGE_TIMER in systemctl_log
    # && 短路:timer 没在转时不会问 service;问了 Result 且为 success 才继续问
    # 上次执行时间戳。两条都要真的发出去,否则「只看 timer / 只看 Result」都能
    # 混过去。
    result_call = f"show {CONVERGE_SERVICE} -p Result --value"
    ran_at_call = f"show {CONVERGE_SERVICE} -p ExecMainExitTimestampMonotonic --value"
    if timer_rc == "0":
        assert result_call in systemctl_log, systemctl_log
    else:
        assert result_call not in systemctl_log, systemctl_log
    if timer_rc == "0" and service_result == "success":
        assert ran_at_call in systemctl_log, systemctl_log
    else:
        assert ran_at_call not in systemctl_log, systemctl_log


# --- #140: 容器日志正文只进主机取证文件,不进公开 Actions 日志 ----------------

LEAK_MARKER = "SECRET-ish-business-payload-do-not-publish"


def _evidence_summary(out: str, kind: str) -> tuple[Path, dict[str, str]]:
    """从 stdout 里取唯一一行取证摘要,返回 (路径, 字段)。"""
    prefix = f"[deploy][evidence] {kind} file="
    matches = [line for line in out.splitlines() if line.startswith(prefix)]
    assert len(matches) == 1, out
    fields = dict(
        part.split("=", 1) for part in matches[0].split() if "=" in part
    )
    return Path(fields["file"]), fields


def test_single_lane_probe_evidence_goes_to_host_file_not_stdout(tmp_path):
    """探针失败时 compose logs 正文里可能是凭据/业务数据,一律不许多印到 stdout。"""
    mock_dir = tmp_path / "bin"
    mock_dir.mkdir()
    env = _base_env(tmp_path, mock_dir=mock_dir, status="500")
    env["GIT_SHA"] = "new2222"
    good = Path(env["STATE_DIR"]) / "last_good_tag"
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_text("old1111\n")
    _write_exec(
        mock_dir / "curl",
        _mock_curl_sequence(tmp_path / "curl-seq.log", [("500", 0), ("500", 0), ("200", 0)]),
    )
    _write_exec(
        mock_dir / "docker",
        _mock_docker_evidence(Path(env["DOCKER_LOG"])),
    )

    result = _run(env)
    out = result.stdout + result.stderr

    assert result.returncode == 1, out
    assert "new-container running" not in out, out
    assert "new-container last-line" not in out, out
    logs_file, logs_fields = _evidence_summary(out, "container-logs")
    assert logs_fields["lines"] == "1", logs_fields
    assert logs_fields["rc"] == "0", logs_fields
    assert "new-container last-line" in logs_file.read_text()
    assert stat.S_IMODE(logs_file.stat().st_mode) == 0o600, oct(logs_file.stat().st_mode)
    assert logs_file.parent == Path(env["STATE_DIR"])

    ps_file, _ = _evidence_summary(out, "compose-ps")
    assert "new-container running" in ps_file.read_text()
    assert stat.S_IMODE(ps_file.stat().st_mode) == 0o600


def test_release_lane_evidence_goes_to_host_file_not_stdout(tmp_path):
    """release 车道的回滚取证同样只留路径/行数/退出码,正文进 STATE_DIR 文件。"""
    env, _ = release_base(tmp_path, evidence_marker=LEAK_MARKER)
    assert release_run(env).returncode == 0
    env["D3_RELEASE_TAG"] = "def567890123"
    release_mock_curl(Path(env["CURL_BIN"]), "500")

    result = release_run(env)
    out = result.stdout + result.stderr

    assert result.returncode != 0, out
    assert LEAK_MARKER not in out, out
    logs_file, logs_fields = _evidence_summary(out, "container-logs")
    assert logs_fields["lines"] == "1", logs_fields
    assert logs_fields["rc"] == "0", logs_fields
    assert LEAK_MARKER in logs_file.read_text()
    assert stat.S_IMODE(logs_file.stat().st_mode) == 0o600, oct(logs_file.stat().st_mode)
    assert logs_file.parent == Path(env["STATE_DIR"])

    ps_file, _ = _evidence_summary(out, "compose-ps")
    assert LEAK_MARKER in ps_file.read_text()
    assert stat.S_IMODE(ps_file.stat().st_mode) == 0o600


# --- 取证文件的命名、权限与保留量（两个车道同一套规则）-----------------------

PULL_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "pull_and_deploy.sh"
RELEASE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release_deploy.sh"
EVIDENCE_FUNCS = ("write_evidence_file", "prune_evidence_files")


def _evidence_function_source(script: Path) -> str:
    """把两个函数原样从脚本里切出来——测的是脚本里真正的那份实现。"""
    text = script.read_text()
    blocks = []
    for name in EVIDENCE_FUNCS:
        start = text.index(f"{name}() {{")
        end = text.index("\n}\n", start) + len("\n}\n")
        blocks.append(text[start:end])
    return "\n".join(blocks)


def _run_evidence_functions(script: Path, tmp_path: Path, body: str):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    env = os.environ | {
        "STATE_DIR": str(state),
        "GIT_SHA": "abc1234",
        "D3_RELEASE_TAG": "rel123456789",
    }
    completed = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + _evidence_function_source(script) + "\n" + body],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    return completed, state


@pytest.mark.parametrize(
    "script", [PULL_SCRIPT, RELEASE_SCRIPT], ids=["pull_and_deploy", "release_deploy"]
)
def test_evidence_file_is_unique_and_0600_at_creation(script, tmp_path):
    """同一秒内连写两次必须是两个文件,且创建出来就是 0600(没有事后 chmod 窗口)。"""
    completed, state = _run_evidence_functions(
        script,
        tmp_path,
        'write_evidence_file container-logs "line-one"; echo;'
        'write_evidence_file container-logs "line-two"; echo',
    )
    out = _combined(completed)

    assert completed.returncode == 0, out
    paths = [
        Path(tok.split("=", 1)[1])
        for line in out.splitlines()
        for tok in line.split()
        if tok.startswith("file=")
    ]
    assert len(paths) == 2, out
    assert paths[0] != paths[1], out
    for path, expected in zip(paths, ("line-one", "line-two")):
        assert path.exists(), path
        assert path.read_text() == expected + "\n"
        assert path.parent == state
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, oct(path.stat().st_mode)


@pytest.mark.parametrize(
    "script", [PULL_SCRIPT, RELEASE_SCRIPT], ids=["pull_and_deploy", "release_deploy"]
)
def test_evidence_files_keep_only_the_latest_twenty_per_kind(script, tmp_path):
    """每次失败都留一份日志会无限堆积;按 kind 只留 20 份,且不动别的文件。"""
    completed, state = _run_evidence_functions(
        script,
        tmp_path,
        'printf "x\\n" > "$STATE_DIR/last_good_tag"\n'
        'write_evidence_file compose-ps "keep-me" > /dev/null; echo\n'
        'for i in $(seq 1 25); do sleep 0.01; write_evidence_file container-logs "run-$i" > /dev/null; done\n'
        'last="$(write_evidence_file container-logs "latest" | sed "s/.*file=//; s/ lines=.*//")"\n'
        'printf "last=%s\\n" "$last"\n',
    )
    out = _combined(completed)

    assert completed.returncode == 0, out
    kept = sorted(state.glob("evidence-container-logs-*.log"))
    assert len(kept) == 20, kept
    contents = {path.read_text() for path in kept}
    assert "run-1\n" not in contents, "最旧的那份必须被删掉"
    # 26 次 container-logs 写入(25 次循环 + latest)只留最新 20 份 → 最旧 6 份消失。
    assert "run-6\n" not in contents, contents
    assert "run-7\n" in contents, contents
    assert "latest\n" in contents
    last = Path(out.split("last=", 1)[1].split()[0])
    assert last.exists(), out
    assert last.read_text() == "latest\n"
    # 换 kind 与状态文件都不受影响。
    assert len(list(state.glob("evidence-compose-ps-*.log"))) == 1
    assert (state / "last_good_tag").read_text() == "x\n"
