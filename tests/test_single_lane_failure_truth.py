"""单镜像部署车道的失败文案与取证外泄(#140 #146 #147 #152)。

这里的断言都在真实子进程里跑:要么直接执行 `scripts/*.sh`(假 docker/curl 夹具),
要么执行从 `build-deploy.yml` 的 deploy step 里抽出来的 bash 片段。
stdout 是"远端脚本 → workflow → 公开 Actions 日志"的序列化边界,所以断言的是
脚本实际输出的字节,不是源码里的字符串。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from test_deferred_deploy_workflow import (
    _deploy_env,
    _seed_ci_templates_scripts,
    _write_transport_fakes,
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
