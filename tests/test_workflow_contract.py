"""T3: static contract checks on the reusable build-deploy.yml.

eng-review A4 (codex#5): the workflow must declare secrets EXPLICITLY and must
NOT use `secrets: inherit`, so a compromised ci-templates can never reach
unrelated org secrets. Also asserts the per-host concurrency group (A3).
"""
import json
import os
from pathlib import Path
import shlex
import subprocess
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build-deploy.yml"
SCRIPT = REPO_ROOT / "scripts" / "pull_and_deploy.sh"

REQUIRED_SECRETS = {
    "ACR_USERNAME", "ACR_PASSWORD", "SSH_DEPLOY_KEY", "KNOWN_HOSTS",
}
# TS_AUTHKEY: 只在 inputs.runner == 'hosted' 时入 tailnet。self 模式宿主机已在
# tailnet,自托管 caller(ci-infra-canary)不必配置;空值由 hosted 路径前置步骤
# fail-fast(见 test_ts_authkey_and_pat_are_optional_and_hosted_path_fails_fast_without_authkey)。
# CI_TEMPLATES_PAT: 仓库公开后 checkout 不再消费。键名保留,现有 caller 仍可显式
# 传递;required: false 让未配置该历史密钥的仓通过静态校验。禁止删键。
# FEISHU_CI_WEBHOOK: 长期可选(#46,不是过渡期)。webhook 2026-09-06 从 vars 迁到
# secrets——vars 不被 Actions 打码,当时每次部署都把完整 URL 写进日志。之所以不设成
# 必需:shoplazza-capabilities 合法地没有 webhook,它的 caller 传的表达式求值为空串,
# 必需会让那个仓卡在 workflow 校验上。取不到值时由 gate notify action 打
# `notify-skipped` warning 跳过,不影响部署结论。
OPTIONAL_SECRETS = {"TS_AUTHKEY", "CI_TEMPLATES_PAT", "FEISHU_CI_WEBHOOK"}
EXPECTED_SECRETS = REQUIRED_SECRETS | OPTIONAL_SECRETS

PINNED_ACTIONS = {
    "actions/checkout": "34e114876b0b11c390a56381ad16ebd13914f8d5",
    "tailscale/github-action": "4e4c49acaa9818630ce0bd7a564372c17e33fb4d",
}


def _load():
    # PyYAML parses the `on:` key as boolean True — load and normalise.
    raw = yaml.safe_load(WORKFLOW.read_text())
    trigger = raw.get("on", raw.get(True))
    return raw, trigger


# ── 通知层:跨仓契约(gate 共用 notify action)──────────────────────────────────
# zlxlabs/gate 的 .github/actions/notify(gate PR #401;@v2 指向
# 425222feeacd56662a8ede9b01d8beea83433cf1)声明的 inputs 键清单,作为跨仓边界
# fixture 保留在此:模板 with: 只允许落在该集合内;gate 侧增删 input 时同步本 fixture。
NOTIFY_ACTION = "zlxlabs/gate/.github/actions/notify@v2"
NOTIFY_ACTION_INPUTS = {"webhook", "title_prefix", "severity", "title", "body", "links"    }

NOTIFY_STEPS = {
    "部署成功回执通知 (opt-in, fail-open)": (
        "assemble_success_receipt",
        "success() && inputs.notify_on_success == true",
        "info",
    ),
    "生产镜像身份未证通知 (P0, fail-open)": (
        "assemble_reconcile_failed",
        "failure() && steps.deploy.outputs.reconcile_failed == 'true'",
        "P0",
    ),
    "回滚健康未证紧急通知 (P0, fail-open)": (
        "assemble_rollback_unhealthy",
        "failure() && steps.deploy.outputs.deferred != 'true' && "
        "steps.deploy.outputs.rollback_unhealthy == 'true'",
        "P0",
    ),
    "部署延期通知 (deferred, fail-open)": (
        "assemble_deferred",
        "failure() && steps.deploy.outputs.deferred == 'true' && "
        "inputs.deferred_deploy == true",
        "P2",
    ),
}


def _steps_by_name(raw):
    return {step.get("name"): step for step in raw["jobs"]["build-deploy"]["steps"]}


def _step_by_id(raw, step_id):
    return next(
        step
        for step in raw["jobs"]["build-deploy"]["steps"]
        if step.get("id") == step_id
    )


def _parse_github_output(text):
    # GitHub 输出文件格式:name=value 单行,或 name<<DELIM ... DELIM 多行。
    result = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" in line:
            name, delim = line.split("<<", 1)
            buf = []
            i += 1
            while i < len(lines) and lines[i] != delim:
                buf.append(lines[i])
                i += 1
            result[name] = "\n".join(buf)
        else:
            name, _, value = line.partition("=")
            result[name] = value
        i += 1
    return result


def _run_assemble_step(step, env, output_path):
    completed = subprocess.run(
        ["bash", "-c", step["run"]],
        text=True,
        capture_output=True,
        env=os.environ | env | {"GITHUB_OUTPUT": str(output_path)},
        check=False,
    )
    parsed = (
        _parse_github_output(output_path.read_text()) if output_path.exists() else {}
    )
    return completed, parsed


def test_workflow_is_workflow_call():
    _, trigger = _load()
    assert "workflow_call" in trigger, "must be a reusable workflow"


def test_workflow_uses_least_privilege_and_immutable_action_references():
    raw, _ = _load()
    assert raw.get("permissions") == {"contents": "read"}

    text = WORKFLOW.read_text()
    for action, sha in PINNED_ACTIONS.items():
        assert f"uses: {action}@{sha}" in text, f"{action} must be pinned to its full commit SHA"


def test_ci_templates_checkout_uses_org_repo_path_not_legacy_personal_path():
    # 2026-07-24:本仓真实地址是 zlxlabs/ci-templates(git remote 可证)。旧个人路径
    # zj1123581321/ci-templates 目前只靠 GitHub 仓库转移重定向才能工作——旧用户名
    # 一旦被他人重新注册,这步 checkout 就会拉到攻击者控制的仓库,而此时 job 已经
    # 握着 6 个部署 secret。统一到组织名下,不依赖重定向兜底。
    text = WORKFLOW.read_text()
    assert "zj1123581321" not in text, "legacy personal repo path must not reappear"
    assert "repository: zlxlabs/ci-templates" in text


def test_ci_templates_checkout_does_not_pass_dead_pat_token():
    # 2026-07-24:ci-templates 迁到 org 后是 public 仓(gh api 实证 visibility=
    # public;旧个人路径是同一 repo id 的重定向)。这一步过去带
    # CI_TEMPLATES_PAT 去 checkout,但该 PAT 在仓库转移到 org 后已失效——带
    # 无效 token 的请求即使对公开仓 GitHub 也回 401,git 转而要求交互输入用户名,
    # canary 实跑(run 30094192249)直接炸在
    # "could not read Username ... terminal prompts disabled"。公开仓 checkout
    # 不需要任何 token,默认 github.token 就够。CI_TEMPLATES_PAT 键名仍留在
    # workflow_call 的 secrets 契约里(现有 caller 还在显式传它,见
    # test_secrets_declared_explicitly_not_inherited),required 已是 false:
    # 未配置该历史密钥的自托管仓不再被静态校验拦住。删键会让仍传递它的
    # caller 校验失败,所以只放开 required,不摘键。
    text = WORKFLOW.read_text()
    assert "token: ${{ secrets.CI_TEMPLATES_PAT }}" not in text, (
        "the ci-templates checkout step must not pass the dead PAT token — "
        "the repo is public now, the default github.token is enough"
    )
    # regression guard: dropping the token line must not turn into silently
    # dropping the secret from the contract too — that stays a v2 decision.
    assert "CI_TEMPLATES_PAT" in text


def test_secrets_declared_explicitly_not_inherited():
    raw, trigger = _load()
    # strip comments — the contract is about real YAML, not prose
    code = "\n".join(
        ln for ln in WORKFLOW.read_text().splitlines()
        if not ln.lstrip().startswith("#")
    )
    assert "inherit" not in code, "must NOT use `secrets: inherit`"
    secrets = trigger["workflow_call"].get("secrets", {})
    assert isinstance(secrets, dict), "secrets must be an explicit mapping"
    assert set(secrets.keys()) == EXPECTED_SECRETS, (
        f"workflow must declare exactly {EXPECTED_SECRETS}, got {set(secrets.keys())}"
    )
    for name, spec in secrets.items():
        assert spec, f"{name} must have a spec"
        want = name not in OPTIONAL_SECRETS
        assert spec.get("required") is want, (
            f"{name} required must be {want} "
            f"(必需组不得被标成可选;可选组的理由见 OPTIONAL_SECRETS 上方注释)"
        )


def test_ts_authkey_and_pat_are_optional_and_hosted_path_fails_fast_without_authkey():
    # required: false 让不配置这两个历史密钥的自托管 caller 通过静态校验。
    # hosted 仍必须有 TS_AUTHKEY:空值在 Connect to Tailscale 之前 fail-fast,
    # 且 secret 只经 env: 传入,不拼进 run: 文本。
    _, trigger = _load()
    secrets = trigger["workflow_call"]["secrets"]
    for name in ("TS_AUTHKEY", "CI_TEMPLATES_PAT"):
        assert name in secrets, name
        assert secrets[name].get("required") is False, (
            f"{name} must stay declared but required: false"
        )

    raw, _ = _load()
    steps = raw["jobs"]["build-deploy"]["steps"]
    names = [step.get("name") for step in steps]
    connect_at = names.index("Connect to Tailscale")
    guard = steps[connect_at - 1]
    connect = steps[connect_at]
    assert guard.get("if") == "inputs.runner == 'hosted'"
    assert connect.get("if") == guard.get("if")
    assert guard["env"]["TS_AUTHKEY"] == "${{ secrets.TS_AUTHKEY }}"
    run = guard["run"]
    assert "${{ secrets." not in run
    assert "${{ secrets.TS_AUTHKEY }}" not in run
    assert "::error::missing TS_AUTHKEY for hosted runner" in run
    assert "exit 1" in run

    missing = subprocess.run(
        ["bash", "-c", run],
        text=True,
        capture_output=True,
        env=os.environ | {"TS_AUTHKEY": ""},
        check=False,
    )
    assert missing.returncode == 1, missing.stderr
    assert "missing TS_AUTHKEY for hosted runner" in missing.stdout

    present = subprocess.run(
        ["bash", "-c", run],
        text=True,
        capture_output=True,
        env=os.environ | {"TS_AUTHKEY": "tskey-auth-not-a-real-secret"},
        check=False,
    )
    assert present.returncode == 0, present.stderr
    assert "missing TS_AUTHKEY for hosted runner" not in present.stdout


def test_ssh_has_keepalive_and_retry():
    # ai-info canary 出现过偶发 `Connection reset ...:22`(重跑即过)。50 服务规模
    # 会常遇 → scp/ssh 必须带 keepalive,且部署 step 自带重试,别让一次抖动炸部署。
    text = WORKFLOW.read_text()
    assert "ServerAliveInterval" in text, "scp/ssh 需 -o ServerAliveInterval 防连接被静默掐断"
    assert "ServerAliveCountMax" in text
    assert "ConnectTimeout" in text, "连接阶段也要有超时,避免挂死"
    low = text.lower()
    assert "retry" in low or "attempt" in low, "部署 step 需对瞬时 SSH 失败重试"
    # 关键:只重试 SSH 传输层失败(退出码 255),不重试脚本真实失败(探针挂→已回滚→exit 1)。
    # 否则一个坏部署会被重拉/重部/重滚 3 遍。255 是 ssh 自身连接失败的专用码。
    assert "255" in text, "重试必须区分 SSH 传输失败(255)与真实部署失败(脚本 exit 1)"


def test_per_host_concurrency_group():
    raw, _ = _load()
    concurrency = raw.get("concurrency", {})
    assert "inputs.host" in str(concurrency.get("group", "")), (
        "concurrency group must key on the target host (A3)"
    )
    assert concurrency.get("cancel-in-progress") is False, (
        "must not cancel an in-flight deploy mid-rollout"
    )


def test_notify_on_success_input_is_optional_boolean_disabled_by_default():
    _, trigger = _load()
    spec = trigger["workflow_call"]["inputs"]["notify_on_success"]
    assert spec["type"] == "boolean"
    assert spec["required"] is False
    assert spec["default"] is False


def test_rollback_safety_input_matches_registry_domain_and_defaults_to_safe():
    _, trigger = _load()
    spec = trigger["workflow_call"]["inputs"]["rollback_safety"]

    assert spec["type"] == "string"
    assert spec["required"] is False
    assert spec["default"] == "safe"

    text = WORKFLOW.read_text()
    assert 'case "$rollback_safety" in' in text
    for value in ("safe", "unsafe", "conditional"):
        assert value in text


def test_unsafe_rollback_safety_is_wired_and_skips_remote_auto_rollback(tmp_path):
    deploy = next(
        step
        for step in _load()[0]["jobs"]["build-deploy"]["steps"]
        if step.get("id") == "deploy"
    )
    run = deploy["run"]
    assert deploy["env"]["ROLLBACK_SAFETY"] == "${{ inputs.rollback_safety }}"
    assert "ROLLBACK_SAFETY='${rollback_safety}'" in run
    assert "rollback_skipped_${rollback_safety}" in run
    assert "automatic rollback skipped per rollback_safety=${rollback_safety}" in run

    source_dir = tmp_path / "ci-templates" / "scripts"
    source_dir.mkdir(parents=True)
    source = source_dir / "pull_and_deploy.sh"
    source.write_text(SCRIPT.read_text())
    captured_script = tmp_path / "captured-script.sh"
    ssh_args = tmp_path / "ssh-args"

    scp = tmp_path / "scp"
    scp.write_text(
        """#!/bin/bash
for arg in "$@"; do
  case "$arg" in
    "$RUNNER_TEMP"/*/pull_and_deploy.sh|"$RUNNER_TEMP"/*/scripts/pull_and_deploy.sh) cp "$arg" "$CAPTURED_SCRIPT" ;;
  esac
done
exit 0
"""
    )
    scp.chmod(0o755)
    ssh = tmp_path / "ssh"
    ssh.write_text(
        """#!/bin/bash
[[ ${!#} == mkdir* ]] && exit 0
printf '%s\\n' "$@" > "$SSH_ARGS"
printf '%s\\n' '[deploy][evidence] result-json: {"image_digest":"","probe":{"status":"failed","final_code":"500","attempts":1,"elapsed_s":0},"outcome":"rollback_skipped_unsafe"}'
exit 4
"""
    )
    ssh.chmod(0o755)
    output = tmp_path / "github-output"

    fixture = run
    env = os.environ | {
        "ACR_REGISTRY": "registry.example.com",
        "ACR_NAMESPACE": "namespace",
        "IMAGE_NAME": "demo",
        "GIT_SHA": "abc1234",
        "SSH_USER": "deploy",
        "DEPLOY_HOST": "host.example",
        "DEPLOY_DIR": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "LOCAL_REGISTRY": "",
        "HEALTHCHECK_URL": "http://localhost/health",
        "HEALTHCHECK_EXPECT_STATUS": "200",
        "HEALTHCHECK_RETRIES": "1",
        "HEALTHCHECK_INTERVAL": "0",
        "HEALTHCHECK_WARMUP": "0",
        "BUSY_LOCK_FILE": "",
        "BUSY_LOCK_TIMEOUT": "600",
        "ONESHOT_SERVICES": "",
        "CAPTURED_SCRIPT": str(captured_script),
        "SSH_ARGS": str(ssh_args),
        "ROLLBACK_SAFETY": "unsafe",
        "GITHUB_REPOSITORY": "zlxlabs/ci-templates",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_OUTPUT": str(output),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }
    completed = subprocess.run(
        ["bash", "-c", fixture],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )

    assert completed.returncode == 4, completed.stdout + completed.stderr
    assert "automatic rollback skipped per rollback_safety=unsafe" in completed.stdout
    unsafe_outputs = output.read_text().splitlines()
    assert "rollback_unhealthy=true" in unsafe_outputs
    assert "rollback_skipped=true" in unsafe_outputs
    assert captured_script.exists(), "scp must receive the guarded script payload"
    guarded = captured_script.read_text()
    assert guarded != source.read_text(), "unsafe input must alter only the uploaded script copy"
    assert 'DEPLOY_OUTCOME="rollback_skipped_${rollback_safety}"' in guarded
    assert "ROLLBACK_SAFETY='unsafe'" in ssh_args.read_text()

    safe_captured = tmp_path / "safe-captured-script.sh"
    safe_result = subprocess.run(
        ["bash", "-c", fixture],
        text=True,
        capture_output=True,
        env=env | {
            "ROLLBACK_SAFETY": "safe",
            "CAPTURED_SCRIPT": str(safe_captured),
            "GITHUB_OUTPUT": str(tmp_path / "safe-github-output"),
        },
        check=False,
    )
    assert safe_result.returncode == 4, safe_result.stdout + safe_result.stderr
    safe_outputs = (tmp_path / "safe-github-output").read_text().splitlines()
    assert "rollback_unhealthy=true" in safe_outputs
    assert "rollback_skipped=false" in safe_outputs
    assert safe_captured.read_bytes() == source.read_bytes(), (
        "safe/default input must upload the original deploy script unchanged"
    )

    conditional_result = subprocess.run(
        ["bash", "-c", fixture],
        text=True,
        capture_output=True,
        env=env | {
            "ROLLBACK_SAFETY": "conditional",
            "GITHUB_OUTPUT": str(tmp_path / "conditional-github-output"),
        },
        check=False,
    )
    assert conditional_result.returncode == 4
    assert "automatic rollback skipped per rollback_safety=conditional" in conditional_result.stdout
    conditional_outputs = (tmp_path / "conditional-github-output").read_text().splitlines()
    assert "rollback_unhealthy=true" in conditional_outputs
    assert "rollback_skipped=true" in conditional_outputs
    assert captured_script.read_text() != source.read_text()

    docker_log = tmp_path / "docker.log"
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/bash
echo "$@" >> "$DOCKER_LOG"
if [ "$1" = pull ] || [ "$1" = tag ]; then exit 0; fi
if [ "$1" = compose ] && [ "$2" = up ]; then exit 0; fi
if [ "$1" = compose ] && [ "$2" = ps ]; then exit 0; fi
if [ "$1" = compose ] && [ "$2" = logs ]; then exit 0; fi
echo "unexpected docker command: $*" >&2
exit 97
"""
    )
    docker.chmod(0o755)
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/bash\nprintf '500'\n")
    curl.chmod(0o755)
    deploy_dir = tmp_path / "app"
    deploy_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "last_good_tag").write_text("old1111\n")
    script_env = env | {
        "ACR_IMAGE": "registry.example.com/namespace/demo",
        "STATE_DIR": str(state_dir),
        "HOST_LOCK": str(tmp_path / "host.lock"),
        "DOCKER_BIN": str(docker),
        "DOCKER_LOG": str(docker_log),
        "CURL_BIN": str(curl),
        "DEPLOY_DIR": str(deploy_dir),
        "PULL_RETRIES": "1",
        "HEALTHCHECK_TIMEOUT": "1",
        "EVIDENCE_TIMEOUT": "1",
        "DEPLOY_ID": "rollback-safety-contract",
    }
    guarded_result = subprocess.run(
        ["bash", str(captured_script)],
        text=True,
        capture_output=True,
        env=script_env,
        check=False,
    )
    assert guarded_result.returncode == 4, guarded_result.stdout + guarded_result.stderr
    assert "rollback safety=unsafe; skipping automatic rollback" in guarded_result.stdout
    receipt = json.loads((state_dir / "last_deploy_result.json").read_text())
    assert receipt["outcome"] == "rollback_skipped_unsafe"
    assert [
        line for line in docker_log.read_text().splitlines()
        if line == "compose up -d"
    ] == ["compose up -d"], "unsafe probe failure must not run a second compose up"


def test_rc4_emergency_notification_distinguishes_skipped_and_unproven_rollback(tmp_path):
    raw, _ = _load()
    steps = raw["jobs"]["build-deploy"]["steps"]
    deploy = next(step for step in steps if step.get("id") == "deploy")
    assemble = _step_by_id(raw, "assemble_rollback_unhealthy")

    assert 'echo "rollback_skipped=true"' in deploy["run"]
    assert 'echo "rollback_skipped=false"' in deploy["run"]
    assert assemble["if"] == (
        "failure() && steps.deploy.outputs.deferred != 'true' && "
        "steps.deploy.outputs.rollback_unhealthy == 'true'"
    ), "both rc=4 cases must continue to send exactly one emergency notification"
    assert assemble["env"]["ROLLBACK_SKIPPED"] == "${{ steps.deploy.outputs.rollback_skipped }}"

    bodies = {}
    titles = {}
    for skipped in ("true", "false"):
        completed, outputs = _run_assemble_step(
            assemble,
            {
                "SVC": "demo",
                "HOST": "host.example",
                "REPO": "zlxlabs/ci-templates",
                "SHA": "abc1234",
                "RUN_URL": "https://example.invalid/run/1",
                "ROLLBACK_SKIPPED": skipped,
            },
            tmp_path / f"out-{skipped}",
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert outputs["severity"] == "P0"
        bodies[skipped] = outputs["body"]
        titles[skipped] = outputs["title"]
        assert json.loads(outputs["links"])[0]["url"] == "https://example.invalid/run/1"

    skipped_phrase = "自动回滚未执行；不健康的新版本仍在运行。"
    unproven_phrase = "新版本健康探针失败,且回滚未能用同预算探针证明旧版本在应答。"
    assert skipped_phrase in bodies["true"]
    assert unproven_phrase not in bodies["true"]
    assert "决定是否手动回滚" in bodies["true"]
    assert "决定是否手动回滚" not in bodies["false"]
    assert unproven_phrase in bodies["false"]
    assert skipped_phrase not in bodies["false"]
    assert "查看回滚前现场证据" in bodies["false"]
    assert "查看回滚前现场证据" not in bodies["true"]
    assert titles["true"] == "自动回滚未执行 · demo"
    assert titles["false"] == "回滚健康未证 · demo"


def test_deploy_result_evidence_is_parsed_into_step_outputs():
    raw, _ = _load()
    deploy = next(
        step for step in raw["jobs"]["build-deploy"]["steps"]
        if step.get("id") == "deploy"
    )
    run = deploy["run"]
    assert "capture_deploy_result" in run
    assert "result_prefix='[deploy][evidence] result-json: '" in run
    for output in (
        "image_digest", "image_source", "probe_status", "probe_attempts",
        "probe_elapsed_s", "outcome",
    ):
        assert f'(\"{output}\",' in run
    assert "result_json" in run
    assert "result_json=\"${line:${#result_prefix}}\"" in run
    assert "remote_output=\"$(\n" in run
    assert "printf '%s\\n' \"$remote_output\"" in run


@pytest.mark.parametrize(
    ("name", "evidence", "remote_rc"),
    [
        ("missing-result-json", "remote log without receipt", 0),
        ("missing-probe", '[deploy][evidence] result-json: {"outcome":"deployed"}', 1),
        (
            "missing-fields",
            '[deploy][evidence] result-json: {"probe":{"status":"ok"}}',
            255,
        ),
    ],
    ids=lambda value: value[0] if isinstance(value, tuple) else str(value),
)
def test_deploy_once_preserves_remote_rc_when_evidence_is_malformed(
    tmp_path, name, evidence, remote_rc
):
    deploy = next(
        step
        for step in _load()[0]["jobs"]["build-deploy"]["steps"]
        if step.get("id") == "deploy"
    )
    run = deploy["run"]
    fixture_end = run.index("\nattempt=1;")
    fixture = (
        run[:fixture_end]
        + '\nrc=0; deploy_once || rc=$?; printf \'deploy_once_rc=%s\\n\' "$rc"; exit "$rc"\n'
    )

    scp = tmp_path / "scp"
    scp.write_text("#!/bin/bash\nexit 0\n")
    scp.chmod(0o755)
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"#!/bin/bash\n[[ ${{!#}} == mkdir* ]] && exit 0\nprintf '%s\\n' {shlex.quote(evidence)}\nexit {remote_rc}\n"
    )
    ssh.chmod(0o755)
    output = tmp_path / "github-output"
    env = os.environ | {
        "SSH_USER": "deploy",
        "DEPLOY_HOST": "host.example",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_REPOSITORY": "zlxlabs/ci-templates",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_OUTPUT": str(output),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }

    completed = subprocess.run(
        ["bash", "-c", fixture],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )

    assert completed.returncode == remote_rc, (
        f"{name}: expected remote rc {remote_rc}, got {completed.returncode}; "
        f"stdout={completed.stdout!r}, stderr={completed.stderr!r}"
    )
    output_text = completed.stdout + completed.stderr
    assert "deploy result evidence missing" in output_text or (
        "deploy result evidence JSON parse failed" in output_text
    )
    assert f"deploy_once_rc={remote_rc}" in output_text


def test_real_deploy_stdout_is_the_receipt_parser_fixture(tmp_path):
    """跨 shell→workflow 边界使用真实脚本 stdout，不手写 result-json。"""
    docker_log = tmp_path / "docker.log"
    docker = tmp_path / "docker"
    docker.write_text(
        f"""#!/bin/bash
echo "$@" >> "{docker_log}"
if [ "$1" = pull ] && [ "$#" -eq 2 ]; then
  exit 0
fi
if [ "$1" = tag ] && [ "$#" -eq 3 ]; then
  exit 0
fi
if [ "$1" = compose ] && [ "$2" = up ] && [ "$3" = -d ] && [ "$#" -eq 3 ]; then
  exit 0
fi
if [ "$1" = compose ] && [ "$2" = config ] && [ "$3" = --services ] && [ "$#" -eq 3 ]; then
  printf '%s\\n' app
  exit 0
fi
if [ "$1" = compose ] && [ "$2" = ps ] && [ "$3" = -q ] && [ "$4" = --status ] && [ "$5" = running ] && [ "$#" -ge 5 ]; then
  printf '%s\\n' cid-app
  exit 0
fi
if [ "$1" = image ] && [ "$2" = inspect ] && [ "$3" = --format ] && [ "$4" = "{{{{index .RepoDigests 0}}}}" ] && [ "$#" -eq 5 ]; then
  printf '%s\\n' registry.example.com/ns/demo@sha256:image
  exit 0
fi
if [ "$1" = image ] && [ "$2" = inspect ] && [ "$3" = --format ] && [ "$4" = "{{{{.Id}}}}" ] && [ "$#" -eq 5 ]; then
  printf '%s\\n' sha256:image
  exit 0
fi
if [ "$1" = image ] && [ "$2" = inspect ] && [ "$4" = --format ] && [ "$5" = "{{{{.Id}}}}" ] && [ "$#" -eq 5 ]; then
  case "$3" in
    registry.example.com/ns/demo:abc1234|demo:latest)
      printf '%s\\n' sha256:image
      exit 0
      ;;
  esac
fi
if [ "$1" = inspect ] && [ "$3" = --format ] && [ "$#" -eq 4 ]; then
  printf '%s\\n' sha256:image
  exit 0
fi
echo "unexpected-docker: $*" >&2
exit 97
"""
    )
    docker.chmod(0o755)
    unexpected = subprocess.run(
        [
            str(docker),
            "image",
            "inspect",
            "registry.example.com/ns/demo:abc1234",
            "--format",
            "{{.Unexpected}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert unexpected.returncode == 97
    assert "unexpected-docker: image inspect registry.example.com/ns/demo:abc1234 --format {{.Unexpected}}" in unexpected.stderr
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/bash\nprintf '200'\n")
    curl.chmod(0o755)
    deploy_dir = tmp_path / "app"
    deploy_dir.mkdir()
    (deploy_dir / "docker-compose.yml").write_text("services: {}\n")
    env = os.environ.copy()
    env.update(
        IMAGE_NAME="demo",
        ACR_IMAGE="registry.example.com/ns/demo",
        GIT_SHA="abc1234",
        DEPLOY_DIR=str(deploy_dir),
        STATE_DIR=str(tmp_path / "state"),
        HOST_LOCK=str(tmp_path / "host.lock"),
        HEALTHCHECK_URL="http://localhost/health",
        HEALTHCHECK_EXPECT_STATUS="200",
        HEALTHCHECK_RETRIES="1",
        HEALTHCHECK_INTERVAL="0",
        HEALTHCHECK_WARMUP="0",
        HEALTHCHECK_TIMEOUT="1",
        DOCKER_BIN=str(docker),
        CURL_BIN=str(curl),
        DEPLOY_ID="workflow-fixture",
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    prefix = "[deploy][evidence] result-json: "
    lines = [line for line in result.stdout.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1
    receipt = json.loads(lines[0][len(prefix):])
    assert receipt["image_id"] == "sha256:image"
    outputs = {
        "image_digest": receipt["image_digest"],
        "probe_status": receipt["probe"]["status"],
        "probe_final_code": receipt["probe"]["final_code"],
        "probe_attempts": receipt["probe"]["attempts"],
        "probe_elapsed_s": receipt["probe"]["elapsed_s"],
        "outcome": receipt["outcome"], "image_source": receipt["image_source"],
    }
    assert outputs == {
        "image_digest": "sha256:image",
        "probe_status": "ok",
        "probe_final_code": "200",
        "probe_attempts": 1,
        "probe_elapsed_s": 0,
        "outcome": "deployed", "image_source": "acr",
    }
    deploy_run = next(
        step["run"]
        for step in _load()[0]["jobs"]["build-deploy"]["steps"]
        if step.get("id") == "deploy"
    )
    assert "result_json" in deploy_run
    for key, value in outputs.items():
        assert f'("{key}",' in deploy_run

    success = next(
        step
        for step in _load()[0]["jobs"]["build-deploy"]["steps"]
        if step.get("id") == "assemble_success_receipt"
    )
    # webhook 与标题前缀不再经 env 进组装 step:webhook 只作为 action 输入
    # (secret 自动打码),标题前缀由 action 渲染进 heading。
    assert success["env"] == {
        "SVC": "${{ inputs.image_name }}",
        "HOST": "${{ inputs.host }}",
        "REPO": "${{ github.repository }}",
        "SHA": "${{ steps.sha.outputs.git_sha }}",
        "IMAGE_DIGEST": "${{ steps.deploy.outputs.image_digest }}",
        "PROBE_STATUS": "${{ steps.deploy.outputs.probe_status }}",
        "PROBE_FINAL_CODE": "${{ steps.deploy.outputs.probe_final_code }}",
        "PROBE_ATTEMPTS": "${{ steps.deploy.outputs.probe_attempts }}",
        "PROBE_ELAPSED_S": "${{ steps.deploy.outputs.probe_elapsed_s }}",
        "OUTCOME": "${{ steps.deploy.outputs.outcome }}",
        "RUN_URL": "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}",
    }


def test_success_receipt_notify_is_opt_in_fail_open_and_complete():
    raw, _ = _load()
    steps = raw["jobs"]["build-deploy"]["steps"]
    reconcile_index = next(
        i for i, step in enumerate(steps)
        if step.get("name", "").startswith("Reconcile deployed image")
    )
    assemble = steps[reconcile_index + 1]
    notify = steps[reconcile_index + 2]
    assert assemble["id"] == "assemble_success_receipt"
    assert assemble["if"] == "success() && inputs.notify_on_success == true"
    assert assemble["continue-on-error"] is True
    assert notify["name"] == "部署成功回执通知 (opt-in, fail-open)"
    assert notify["if"] == "success() && inputs.notify_on_success == true"
    assert notify["continue-on-error"] is True
    assert notify["uses"] == NOTIFY_ACTION
    run = assemble["run"]
    assert "success receipt skipped:" in run
    assert "image_digest" in run
    assert "probe_status" in run
    for field in (
        "PROBE_FINAL_CODE", "PROBE_ATTEMPTS", "PROBE_ELAPSED_S",
        "IMAGE_DIGEST", "OUTCOME", "RUN_URL",
    ):
        assert field in run
    assert "部署成功" in run
    assert "镜像对账已通过" in run


def test_success_receipt_assemble_emits_all_receipt_fields(tmp_path):
    raw, _ = _load()
    assemble = _step_by_id(raw, "assemble_success_receipt")
    env = {
        "SVC": "contract-service",
        "HOST": "contract-host",
        "REPO": "zlxlabs/ci-templates",
        "SHA": "0123456789ab",
        "IMAGE_DIGEST": "sha256:contract",
        "PROBE_STATUS": "ok",
        "PROBE_FINAL_CODE": "200",
        "PROBE_ATTEMPTS": "1",
        "PROBE_ELAPSED_S": "3",
        "OUTCOME": "deployed",
        "RUN_URL": "https://example.test/actions/runs/123",
    }
    completed, outputs = _run_assemble_step(assemble, env, tmp_path / "out")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert outputs["severity"] == "info"
    assert outputs["title"] == "部署成功 · contract-service"
    for value in (
        "contract-service", "contract-host", "zlxlabs/ci-templates",
        "0123456789ab", "sha256:contract", "status=ok",
        "final_code=200", "attempts=1", "elapsed_s=3",
        "outcome=deployed",
    ):
        assert value in outputs["body"]
    assert json.loads(outputs["links"]) == [
        {"text": "查看部署 Run", "url": "https://example.test/actions/runs/123"}
    ]


def test_success_receipt_skips_without_digest_and_emits_no_severity(tmp_path):
    # 回执证据缺失时宁可不发:组装 step 打 warning 并失败,severity 不写出,
    # 下游 notify step 因 severity 为空被 action 拒绝(notify-invalid-severity,
    # 被 continue-on-error 吸收)——不会发出缺字段的假回执。
    raw, _ = _load()
    assemble = _step_by_id(raw, "assemble_success_receipt")
    env = {
        "SVC": "contract-service",
        "HOST": "contract-host",
        "REPO": "zlxlabs/ci-templates",
        "SHA": "0123456789ab",
        "IMAGE_DIGEST": "",
        "PROBE_STATUS": "ok",
        "PROBE_FINAL_CODE": "200",
        "PROBE_ATTEMPTS": "1",
        "PROBE_ELAPSED_S": "3",
        "OUTCOME": "deployed",
        "RUN_URL": "https://example.test/actions/runs/123",
    }
    completed, outputs = _run_assemble_step(assemble, env, tmp_path / "out")
    assert completed.returncode != 0, completed.stdout + completed.stderr
    assert "::warning::success receipt skipped: image_digest" in completed.stdout
    assert "severity" not in outputs


def test_deploy_notify_title_prefix_is_repo_variable_with_default():
    text = WORKFLOW.read_text()
    assert "vars.FEISHU_CI_TITLE_PREFIX" in text
    assert "FEISHU_TITLE_PREFIX" not in text
    assert "[zlxlabs·CI]" in text
    assert text.count("title_prefix: ${{ vars.FEISHU_CI_TITLE_PREFIX }}") == 4


def test_notify_steps_call_gate_notify_action_with_contract_inputs():
    # 跨发布边界:模板 -> notify@v2 输入面。if 与 expected 逐字相等,闭集穷举。
    # webhook 只能来自 secrets.FEISHU_CI_WEBHOOK(#46:vars 不打码会进日志)。
    raw, _ = _load()
    steps = _steps_by_name(raw)
    notify_names = {
        step.get("name")
        for step in raw["jobs"]["build-deploy"]["steps"]
        if step.get("uses") == NOTIFY_ACTION
    }
    assert notify_names == set(NOTIFY_STEPS), "notify action steps 必须穷举且仅含允许的通知"
    for name, (assemble_id, condition, _severity) in NOTIFY_STEPS.items():
        step = steps[name]
        assert step["uses"] == NOTIFY_ACTION
        assert step["continue-on-error"] is True
        assert step["if"] == condition, f"{name} 触发条件必须与 base 逐字一致"
        with_inputs = step["with"]
        assert set(with_inputs) <= NOTIFY_ACTION_INPUTS, (
            f"{name} with: 超出 action 声明的 inputs: "
            f"{set(with_inputs) - NOTIFY_ACTION_INPUTS}"
        )
        assert {"webhook", "title_prefix", "severity", "title", "body", "links"} <= set(with_inputs)
        assert with_inputs["webhook"] == "${{ secrets.FEISHU_CI_WEBHOOK }}"
        assert with_inputs["title_prefix"] == "${{ vars.FEISHU_CI_TITLE_PREFIX }}"
        for field in ("severity", "title", "body", "links"):
            assert with_inputs[field] == (
                f"${{{{ steps.{assemble_id}.outputs.{field} }}}}"
            )
        # 组装 step 与 notify step 同条件、同 fail-open,且 run 内不内联 ${{ }} 用户可控字段。
        assemble = _step_by_id(raw, assemble_id)
        assert assemble["if"] == condition
        assert assemble["continue-on-error"] is True
        assert "${{ secrets." not in assemble["run"]
        assert "${{ inputs." not in assemble["run"]


def test_no_direct_channel_posting_remains_in_template():
    # 发送逻辑全部收拢进 gate notify action:模板内不得残留直连 webhook 的代码。
    text = WORKFLOW.read_text()
    assert text.count(f"uses: {NOTIFY_ACTION}") == 4
    assert "open.feishu.cn" not in text
    assert "open.larksuite.com" not in text
    assert "vars.FEISHU_CI_WEBHOOK" not in text
    assert '"$webhook"' not in text
    assert "FEISHU_WEBHOOK" not in text
    assert "msg_type" not in text
    assert "interactive" not in text
    for token in ("is not configured", "response parse failed",
                  "request failed or timed out", "swallowed", "skip notify"):
        assert token not in text


def test_failure_side_notify_assembles_emit_expected_fields(tmp_path):
    raw, _ = _load()
    env = {
        "SVC": "contract-service",
        "HOST": "contract-host",
        "REPO": "zlxlabs/ci-templates",
        "SHA": "0123456789ab",
        "RUN_URL": "https://example.test/actions/runs/123",
        "ROLLBACK_SKIPPED": "false",
    }
    expectations = {
        "assemble_reconcile_failed": ("P0", "生产镜像身份未证 · contract-service", "查看部署 Run"),
        "assemble_rollback_unhealthy": ("P0", "回滚健康未证 · contract-service", "立即上机处置"),
    }
    for assemble_id, (severity, title, link_text) in expectations.items():
        assemble = _step_by_id(raw, assemble_id)
        completed, outputs = _run_assemble_step(
            assemble, env, tmp_path / f"out-{assemble_id}"
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert outputs["severity"] == severity
        assert outputs["title"] == title
        for value in (
            "contract-service", "contract-host",
            "zlxlabs/ci-templates", "0123456789ab",
        ):
            assert value in outputs["body"], f"{assemble_id} body 缺 {value}"
        assert json.loads(outputs["links"]) == [
            {"text": link_text, "url": "https://example.test/actions/runs/123"}
        ]
        if assemble_id == "assemble_reconcile_failed":
            for phrase in (
                "Reconcile 步骤", "生产可能正在跑",
                "镜像身份未证", "立即核对运行中容器镜像 SHA",
            ):
                assert phrase in outputs["body"], f"{assemble_id} body 缺 {phrase}"


# --- busy-lock gate: inputs 透传 + rc=3 deferred 分流 + 双卡通知 --------------

def test_busy_lock_inputs_declared_with_safe_defaults():
    raw, trigger = _load()
    inputs = trigger["workflow_call"]["inputs"]

    assert "busy_lock_file" in inputs
    assert inputs["busy_lock_file"].get("default") == ""
    assert inputs["busy_lock_file"].get("required") is not True

    assert "busy_lock_timeout" in inputs
    assert inputs["busy_lock_timeout"].get("default") == "600"


def test_busy_lock_env_is_passed_through_to_deploy_step():
    text = WORKFLOW.read_text()
    assert "BUSY_LOCK_FILE" in text
    assert "BUSY_LOCK_TIMEOUT" in text
    assert "inputs.busy_lock_file" in text
    assert "inputs.busy_lock_timeout" in text


def test_deferred_exit_code_writes_output_before_nonzero_exit():
    text = WORKFLOW.read_text()
    assert "deferred=true" in text
    assert "GITHUB_OUTPUT" in text
    # rc=3 判断必须先于笼统的 "!= 255" 判断,否则 deferred 会被误判为
    # "已按探针门自动回滚" 报错退出,语义就错了。
    idx_rc3 = text.index('"$rc" -eq 3')
    idx_rc_ne_255 = text.index('"$rc" -ne 255')
    assert idx_rc3 < idx_rc_ne_255, "rc=3 分支必须在 != 255 判断之前"


def test_rollback_unhealthy_rc4_is_routed_before_transport_guard():
    text = WORKFLOW.read_text()
    idx_rc4 = text.index('"$rc" -eq 4')
    idx_rc_ne_255 = text.index('"$rc" -ne 255')
    assert idx_rc4 < idx_rc_ne_255, "rc=4 分支必须在 != 255 判断之前"
    assert "rollback_unhealthy=true" in text
    assert 'echo "::error::deploy failed (rc=4)' in text
    assert 'exit 4' in text


def test_deploy_output_write_failures_do_not_skip_rc4_exit():
    text = WORKFLOW.read_text()
    start = text.index('if [ "$rc" -eq 4 ]; then')
    end = text.index('if [ "$rc" -ne 255 ]; then', start)
    branch = text[start:end]
    output = 'echo "rollback_unhealthy=true" >> "$GITHUB_OUTPUT"'
    assert f'{output} || echo "::warning::' in branch
    assert branch.index("::error::") < branch.index("exit 4")


def test_deferred_output_write_failure_does_not_skip_rc3_exit():
    text = WORKFLOW.read_text()
    start = text.index('if [ "$rc" -eq 3 ]; then')
    end = text.index('if [ "$rc" -eq 4 ]; then', start)
    branch = text[start:end]
    output = 'echo "deferred=true" >> "$GITHUB_OUTPUT"'
    assert f'{output} || echo "::warning::' in branch
    assert branch.index("::warning::deploy DEFERRED") < branch.index("exit 3")


def test_red_card_distinguishes_deploy_only_from_rc5_double_red():
    # rc=5 让 Deploy 与 Reconcile 两 step 同红。若首句仍写「Deploy 步骤红 = 已回滚」，
    # on-call 会把对账失败当成已回滚。单红与双红必须分行。
    text = WORKFLOW.read_text()
    assert "**Deploy 步骤**红且 **没有** Reconcile 红:" in text
    assert "Deploy 与 Reconcile **同时**红 = 对账失败（rc=5）" in text
    assert "按 Reconcile 那条处置" in text
    assert "**不要**按已回滚处置" in text
    assert "**Deploy 步骤**红:未部署成功" not in text


def test_post_deploy_image_reconciliation_is_success_only_and_checks_all_layers():
    # Aligned with #35: reconcile runs inside pull_and_deploy.sh while HOST_LOCK
    # is held; the workflow step is a thin shell that only re-emits rc=5.
    raw, _ = _load()
    steps = raw["jobs"]["build-deploy"]["steps"]
    deploy_index = next(i for i, step in enumerate(steps) if step.get("id") == "deploy")
    reconcile_index = next(
        i for i, step in enumerate(steps)
        if step.get("name", "").startswith("Reconcile deployed image")
    )
    reconcile = steps[reconcile_index]

    assert reconcile_index == deploy_index + 1, (
        "image reconciliation must run immediately after the deploy step"
    )
    assert reconcile["if"] == "failure() && steps.deploy.outputs.reconcile_failed == 'true'", (
        "thin shell must only run when deploy already mapped rc=5; deferred and "
        "ordinary deploy failures must skip it"
    )

    deploy_run = steps[deploy_index]["run"]
    assert 'if [ "$rc" -eq 5 ]; then' in deploy_run
    assert "reconcile_failed=true" in deploy_run
    assert deploy_run.index('if [ "$rc" -eq 5 ]; then') < deploy_run.index(
        "reconcile_failed=true"
    )
    assert deploy_run.index('if [ "$rc" -eq 5 ]; then') < deploy_run.index(
        '"$rc" -ne 255'
    )

    thin = reconcile["run"]
    assert "printf -v RECONCILE_COMMAND" not in thin
    assert "bash -s" not in thin
    assert "ssh " not in thin
    assert "image reconcile assertion failed" in thin

    script = SCRIPT.read_text()
    after_do_deploy = script[script.index("rc=0\ndo_deploy || rc=$?"):]
    assert "reconcile_deployed_image" in after_do_deploy
    assert after_do_deploy.index("reconcile_deployed_image") < after_do_deploy.index(
        "flock -u 9"
    )
    flock_acquire = script.index("\nflock 9\n")
    flock_release = script.rindex("flock -u 9")
    call_at = script.index("reconcile_deployed_image", flock_acquire)
    assert flock_acquire < call_at < flock_release

    assert 'RECONCILE_CMD_TIMEOUT="${RECONCILE_CMD_TIMEOUT:-60}"' in script
    assert "reconcile_docker()" in script
    assert 'reconcile_docker image inspect "${ACR_IMAGE}:${GIT_SHA}"' in script
    assert 'reconcile_docker image inspect "${IMAGE_NAME}:latest"' in script
    assert 'ps -q --status running' in script
    assert '"${non_oneshot_services[@]}"' in script
    assert "image reconcile values:" in script
    assert "expected_id=" in script and "latest_id=" in script and "running_ids=" in script
    assert "rc=5" in after_do_deploy
    assert "::notice::image reconcile passed" in script


def test_remote_script_path_is_unique_per_run():
    # code review round 4 (P1): a fixed remote path (/tmp/pull_and_deploy.sh) is
    # NOT isolated across different service repos deploying to the same host —
    # GitHub concurrency groups are per-repo, not cross-repo. Two service repos
    # racing on the same box would clobber each other's script file, silently
    # executing whatever got written last (e.g. an old script without the
    # busy-lock gate logic, even though the busy-lock env vars were passed).
    # The remote path must be unique per workflow run so concurrent deploys
    # from different repos never collide on the same file.
    text = WORKFLOW.read_text()

    assert "GITHUB_RUN_ID" in text, "remote script path must be derived from the run id to be unique per run"

    # the same variable must be used both when scp'ing the script up and when
    # ssh invoking `bash <path>` — otherwise the two paths could drift apart.
    assert "REMOTE_SCRIPT" in text, "expected a REMOTE_SCRIPT variable naming the unique remote path"
    assert '${REMOTE_SCRIPT}' in text or "$REMOTE_SCRIPT" in text

    # used-then-deleted: the remote script must be cleaned up after execution.
    assert 'REMOTE_SCRIPT="${REMOTE_DIR}/pull_and_deploy.sh"' in text
    assert "bash '${REMOTE_SCRIPT}'; rc=\\$?; rm -rf -- '${REMOTE_DIR}'" in text

    # regression guard: the old fixed path must be gone entirely.
    assert ":/tmp/pull_and_deploy.sh" not in text, "fixed remote path must not reappear — it's the bug this test guards against"

    # P1-1 parity: GITHUB_RUN_ID is only guaranteed unique within a single repo —
    # two different service repos deploying to the same host concurrently could
    # collide on run id (concurrency groups are per-repo too). The remote path
    # must also be anchored in repo identity, not just run id/attempt.
    assert "GITHUB_REPOSITORY" in text, (
        "remote script path must also be derived from repo identity, since "
        "GITHUB_RUN_ID alone is not unique across repositories"
    )
    assert "repo_slug" in text
    idx_remote_dir_def = text.index('REMOTE_DIR="')
    remote_dir_line_end = text.index("\n", idx_remote_dir_def)
    remote_dir_line = text[idx_remote_dir_def:remote_dir_line_end]
    assert "repo_slug" in remote_dir_line, (
        "repo_slug must appear directly in the REMOTE_DIR path assembly"
    )


def test_rc3_after_prior_transport_failure_defers_with_uncertainty_warning():
    # 2026-07-24 减法重构:拆除"255 后自动判成功"证明机器(pre_good 基线捕获 +
    # remote_good 复核 + __unknown__ 哨兵 + 三条件提升,曾经历 R5/R6 两轮加固)。
    # 证明条件本身(历史同值假阳性、基线不可得语义、竞态窗口)在两轮 code review
    # 中先后被打洞,维护面大于价值,已整体拆除。回归诚实语义:本 run 出过 255 之后
    # 远端状态本质不确定,rc=3 一律按 deferred 处理,只是额外打一条"状态不确定"
    # 的告警,不再尝试反查远端状态来判定"其实已经成功"。
    text = WORKFLOW.read_text()

    # 证明机器必须已被整体拆除 —— 不应再出现基线/复核相关的变量名或哨兵值。
    assert "pre_good" not in text, "post-255 baseline capture must be gone"
    assert "remote_good" not in text, "post-255 remote recheck must be gone"
    assert "last_good_tag" not in text, (
        "the rc=3 recheck reading the host's last_good_tag must be gone"
    )
    assert "__unknown__" not in text, "the baseline-unknown sentinel must be gone"
    assert "_qdir" not in text, (
        "the %q-escaped DEPLOY_DIR token that only served the deleted recheck "
        "must be gone too"
    )

    # had_transport_failure 的追踪逻辑保留:循环前初始化、确认 255 后才置位 ——
    # 这是诚实告警仍然依赖的信号,不是本次拆除的对象。
    idx_init = text.index("had_transport_failure=0")
    idx_rc3 = text.index('"$rc" -eq 3')
    idx_rc_ne_255 = text.index('"$rc" -ne 255')
    idx_set = text.index("had_transport_failure=1")
    assert idx_init < idx_rc3, "had_transport_failure must be initialised before the loop"
    # the flag is set once rc is known to be 255, i.e. after the "!= 255" guard
    assert idx_rc_ne_255 < idx_set, "had_transport_failure=1 must be set on the confirmed-255 path"

    # 诚实告警保留:这是整套新语义的核心 —— 断过线就说"不确定",而不是悄悄判成功。
    assert (
        "::warning::transport was interrupted earlier in this run; remote state "
        "may have advanced beyond what 'deferred' implies" in text
    ), "the honest uncertainty warning must remain after dropping auto-promotion"

    # regression guard: deferred=true must still exist as the (only) outcome.
    assert "deferred=true" in text, "rc=3 must still fall through to deferred"


def test_deferred_and_ordinary_failure_do_not_send_notifications():
    raw, _ = _load()
    steps = raw["jobs"]["build-deploy"]["steps"]
    notify_names = {
        step.get("name") for step in steps if step.get("uses") == NOTIFY_ACTION
    }
    assert notify_names == set(NOTIFY_STEPS)
    assert "部署失败通知 (P0, fail-open)" not in notify_names
    text = WORKFLOW.read_text()
    assert "<at id=all>" not in text
    assert '<at user_id="all">' not in text
    assert "failure() && steps.deploy.outputs.deferred == 'true' && inputs.deferred_deploy == true" in text
    assert "steps.deploy.outputs.rollback_unhealthy != 'true'" not in text


def test_checkouts_do_not_persist_credentials_and_ci_templates_leaves_build_context():
    # P1-B (codex review): actions/checkout defaults to persist-credentials:
    # true, which writes the (in the ci-templates checkout's case, PAT-backed)
    # token into .git/config. Nothing after checkout needs git credentials —
    # deploy is pure SSH/scp/docker. Worse, .ci-templates lives inside this
    # job's `build_context: "."` — a caller Dockerfile with `COPY . .` would
    # bake the CI_TEMPLATES_PAT-backed .git/config *and* the private
    # ci-templates source straight into the image layer pushed to ACR. Both
    # checkouts must disable credential persistence, and ci-templates must be
    # relocated out of the build context (into $RUNNER_TEMP) before the build
    # step runs, with every later reference following it there.
    text = WORKFLOW.read_text()
    assert text.count("persist-credentials: false") >= 2, (
        "both the caller-repo and ci-templates checkout steps must set "
        "persist-credentials: false"
    )
    assert 'mv .ci-templates "$RUNNER_TEMP/ci-templates"' in text or \
        "mv .ci-templates \"$RUNNER_TEMP/ci-templates\"" in text, (
        "ci-templates must be moved out of the build_context (.) after checkout"
    )
    assert ".ci-templates/scripts/" not in text, (
        "no step may reference ci-templates scripts at their original "
        "in-build-context path once the relocation step exists — every "
        "reference must go through $RUNNER_TEMP/ci-templates/scripts/"
    )
    assert '$RUNNER_TEMP/ci-templates/scripts/push_to_acr.sh' in text
    assert '$RUNNER_TEMP/ci-templates/scripts/pull_and_deploy.sh' in text

    # the relocation must happen before the build step consumes push_to_acr.sh
    idx_mv = text.index('mv .ci-templates')
    idx_build_push = text.index('push_to_acr.sh')
    assert idx_mv < idx_build_push, (
        "ci-templates must be relocated before the build step references its scripts"
    )


def test_run_steps_do_not_directly_expand_inputs():
    # P1-A (codex review round 5): GitHub Actions substitutes ${{ }} expressions
    # into `run:` text via plain textual replacement BEFORE the shell ever sees
    # it -- it is not shell variable injection, it is a text splice. If the
    # substituted value contains a newline, whatever text follows the
    # substitution point on that line (even inside a shell comment) becomes a
    # new, literally-executed shell command. At this point in the job the
    # runner already holds ACR/SSH credentials, so this is a high-value
    # injection surface. `inputs.*` values must be routed through the step's
    # `env:` mapping and referenced as "$VAR" in the script body instead of
    # being spliced directly into `run:` text.
    #
    # P1-A follow-up (round 5 leftover, closed out on coordinator direction):
    # the same text-splice hazard applies to `${{ secrets.* }}` -- the round 5
    # fix only routed `inputs.*` out of run: text and explicitly left the 3
    # `secrets.*` splices (ACR login, SSH key setup) in place as an accepted-
    # risk item. This test now also guards against `${{ secrets.` regressing
    # back into run: text.
    raw, _ = _load()
    for job_name, job in raw["jobs"].items():
        for step in job.get("steps", []):
            run = step.get("run")
            if not run:
                continue
            assert "${{ inputs." not in run, (
                f"step {step.get('name')!r} in job {job_name!r} must not expand "
                "${{ inputs.* }} directly in its run: text -- route it through "
                "env: instead"
            )
            assert "${{ secrets." not in run, (
                f"step {step.get('name')!r} in job {job_name!r} must not expand "
                "${{ secrets.* }} directly in its run: text -- route it through "
                "env: instead"
            )


def test_ssh_user_and_host_are_syntax_validated_before_use():
    # P1-B (codex review round 5): if ssh_user starts with '-', the assembled
    # "${SSH_USER}@${DEPLOY_HOST}:path" argument itself starts with '-' and
    # scp/ssh parse it as a command-line option (e.g. a crafted
    # -oProxyCommand=... value), not as a user@host target -- double-quoting
    # does not stop this, because the problem is scp/ssh's own option parsing,
    # not shell word-splitting. Both values must be validated against a safe
    # character class before their first use in deploy_once()/SSH_OPTS.
    text = WORKFLOW.read_text()
    assert 'SSH_USER" =~' in text, (
        "ssh_user must be regex-validated against a safe charset before use"
    )
    assert 'DEPLOY_HOST" =~' in text, (
        "host must be regex-validated against a safe charset before use"
    )


# --- local registry pull/push (opt-in; empty default = today's ACR-only behavior) ---

def test_local_registry_input_declared_with_safe_default():
    raw, trigger = _load()
    inputs = trigger["workflow_call"]["inputs"]

    assert "local_registry" in inputs
    assert inputs["local_registry"].get("default") == ""
    assert inputs["local_registry"].get("required") is not True


def test_local_registry_env_wired_to_push_and_deploy_steps():
    text = WORKFLOW.read_text()
    # 必须显式路由到两个 step 的 env:(push 步骤 + deploy 步骤),不能只接一处；
    # 同一模式出现两次即证明两处都接了。
    assert text.count(
        "LOCAL_REGISTRY: ${{ steps.resolve_registry.outputs.local_registry }}"
    ) == 2, (
        "local_registry must be routed through env: to both the push step and "
        "the deploy step, both reading the resolve_registry step output"
    )


# --- local registry resolution (runner=self 默认继承 vars.LOCAL_REGISTRY) --------
# gate-hub#2837:self 模式默认继承组织/仓库级 Variable LOCAL_REGISTRY,全组织零配置
# 启用内网 registry。解析逻辑写在 workflow 的 resolve_registry step 里,这里把该
# step 的 run 脚本原样抽出来用 bash 真跑,断言它写进 GITHUB_OUTPUT 的值——静态
# 断言挡不住分支写错(空串 falsy 陷阱正是本卡的坑)。

def _resolve_registry_step():
    raw, _ = _load()
    return _step_by_id(raw, "resolve_registry")


def _run_resolve_registry(step, input_local_registry, input_runner, var_local_registry, tmp_path):
    output_path = tmp_path / "resolve_registry_output"
    env = {
        "INPUT_LOCAL_REGISTRY": input_local_registry,
        "INPUT_RUNNER": input_runner,
        "VAR_LOCAL_REGISTRY": var_local_registry,
        "GITHUB_OUTPUT": str(output_path),
    }
    completed = subprocess.run(
        ["bash", "-c", step["run"]],
        text=True,
        capture_output=True,
        env=os.environ | env,
        check=False,
    )
    parsed = (
        _parse_github_output(output_path.read_text()) if output_path.exists() else {}
    )
    return completed, parsed


def test_resolve_registry_step_declared_with_env_inputs():
    step = _resolve_registry_step()
    env = step["env"]
    assert env["INPUT_LOCAL_REGISTRY"] == "${{ inputs.local_registry }}"
    assert env["INPUT_RUNNER"] == "${{ inputs.runner }}"
    assert env["VAR_LOCAL_REGISTRY"] == "${{ vars.LOCAL_REGISTRY }}"


@pytest.mark.parametrize("disabled", ["off", "none"])
def test_resolve_registry_explicit_off_or_none_disables(disabled, tmp_path):
    step = _resolve_registry_step()
    completed, parsed = _run_resolve_registry(
        step, disabled, "self", "registry.example:5001", tmp_path
    )
    assert completed.returncode == 0, completed.stderr
    assert parsed.get("local_registry") == "", (
        "an explicit off/none input must disable the local registry even when "
        "the org Variable is set"
    )


def test_resolve_registry_explicit_input_wins_over_variable(tmp_path):
    step = _resolve_registry_step()
    completed, parsed = _run_resolve_registry(
        step, "explicit.example:5001", "self", "var.example:5001", tmp_path
    )
    assert completed.returncode == 0, completed.stderr
    assert parsed.get("local_registry") == "explicit.example:5001"


def test_resolve_registry_self_inherits_org_variable(tmp_path):
    step = _resolve_registry_step()
    completed, parsed = _run_resolve_registry(
        step, "", "self", "var.example:5001", tmp_path
    )
    assert completed.returncode == 0, completed.stderr
    assert parsed.get("local_registry") == "var.example:5001", (
        "runner=self with no explicit input must inherit vars.LOCAL_REGISTRY"
    )


def test_resolve_registry_self_without_variable_stays_empty(tmp_path):
    step = _resolve_registry_step()
    completed, parsed = _run_resolve_registry(step, "", "self", "", tmp_path)
    assert completed.returncode == 0, completed.stderr
    assert parsed.get("local_registry") == ""


def test_resolve_registry_hosted_ignores_variable(tmp_path):
    step = _resolve_registry_step()
    completed, parsed = _run_resolve_registry(
        step, "", "hosted", "var.example:5001", tmp_path
    )
    assert completed.returncode == 0, completed.stderr
    assert parsed.get("local_registry") == "", (
        "runner=hosted must keep the local registry disabled even when the "
        "org Variable is set"
    )


@pytest.mark.parametrize("bad", ["registry.example:5001\nevil=1", "registry.example:5001\rinjected=1"])
def test_resolve_registry_rejects_newline_values(bad, tmp_path):
    # GITHUB_OUTPUT 是行分隔的 key=value:值里带换行会被当成新的一条输出,
    # 等于让一个变量伪造 step output。必须 fail loud 且不写出任何输出。
    step = _resolve_registry_step()
    completed, parsed = _run_resolve_registry(step, "", "self", bad, tmp_path)
    assert completed.returncode != 0, "a newline in the resolved value must fail loud"
    assert "::error::" in completed.stdout + completed.stderr
    assert "local_registry" not in parsed
    assert "evil" not in parsed and "injected" not in parsed


def test_local_image_is_composed_from_parts_and_conditioned_on_local_registry():
    text = WORKFLOW.read_text()
    assert 'LOCAL_IMAGE="${LOCAL_REGISTRY}/${ACR_NAMESPACE}/${IMAGE_NAME}"' in text, (
        "LOCAL_IMAGE must mirror ACR_IMAGE's own composition (same namespace/image_name parts)"
    )
    # LOCAL_REGISTRY 为空(默认)时 LOCAL_IMAGE 必须保持空字符串——这是与 pull_and_deploy.sh
    # 的 opt-in 判断 `[ -n "$LOCAL_IMAGE" ]` 对齐的前置条件。
    assert '[ -n "$LOCAL_REGISTRY" ]' in text


def test_local_image_passed_through_to_remote_script():
    text = WORKFLOW.read_text()
    assert "LOCAL_IMAGE='${LOCAL_IMAGE}'" in text, (
        "LOCAL_IMAGE must be forwarded into the remote pull_and_deploy.sh invocation, "
        "the same way ACR_IMAGE already is"
    )


def test_orphaned_remote_script_cleaned_up_when_retries_exhausted():
    # P2-B (codex review round 5): REMOTE_DIR's path is fixed for the whole
    # job (constructed once before the retry loop, not per-attempt), so if
    # scp/ssh keep failing at the transport layer (rc=255) across every
    # retry, the remote script never gets a chance to run its own cleanup,
    # and nothing else ever removes the orphaned /tmp directory once retries
    # are exhausted. A best-effort ssh rm -rf cleanup must run right before the
    # final give-up `exit 1` in the "attempt >= max_attempts" branch.
    text = WORKFLOW.read_text()
    assert "rm -rf -- '${REMOTE_DIR}'" in text, (
        "must best-effort clean up the orphaned REMOTE_DIR on the host "
        "when transport retries are exhausted"
    )
    idx_giveup = text.index("SSH transport failed after ${max_attempts} attempts (rc=255)")
    idx_cleanup = text.index("rm -rf -- '${REMOTE_DIR}'", idx_giveup)
    idx_exit1 = text.index("exit 1", idx_giveup)
    assert idx_giveup < idx_cleanup < idx_exit1, (
        "cleanup must happen inside the exhausted-retries branch, before its "
        "final exit 1"
    )


def test_oneshot_services_input_declared_with_empty_default():
    _, trigger = _load()
    spec = trigger["workflow_call"]["inputs"]["oneshot_services"]
    assert spec["type"] == "string"
    assert spec["required"] is False
    assert spec["default"] == ""


def test_oneshot_services_env_is_passed_through_to_deploy_step():
    text = WORKFLOW.read_text()
    assert "ONESHOT_SERVICES: ${{ inputs.oneshot_services }}" in text
    assert "ONESHOT_SERVICES='${ONESHOT_SERVICES}'" in text


def test_oneshot_services_rc4_error_includes_schema_hint_when_declared():
    text = WORKFLOW.read_text()
    start = text.index('if [ "$rc" -eq 4 ]; then')
    end = text.index('if [ "$rc" -ne 255 ]; then', start)
    branch = text[start:end]
    assert 'if [ -n "$ONESHOT_SERVICES" ]; then' in branch
    assert "manual verification required" in branch
