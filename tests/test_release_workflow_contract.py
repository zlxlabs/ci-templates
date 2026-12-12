"""Static contract checks for the independent multi-image reusable workflow."""
import json
import os
from pathlib import Path
import re
import subprocess

import pytest
import yaml

from test_push_alias import SCRIPT as ALIAS_PUSHER
from test_push_to_acr import SCRIPT as BUILD_PUSHER, _all_recorded_argv, _write_fake_docker
from test_release_input import SCRIPT as NORMALIZER, valid_images

WORKFLOW = Path(__file__).parents[1] / ".github" / "workflows" / "build-deploy-release.yml"
SCRIPT = Path(__file__).parents[1] / "scripts" / "release_deploy.sh"


def load():
    raw = yaml.safe_load(WORKFLOW.read_text())
    return raw, raw.get("on", raw.get(True))


def test_release_workflow_contract_and_declared_secrets():
    raw, trigger = load()
    assert "workflow_call" in trigger
    call = trigger["workflow_call"]
    assert call["inputs"]["images_json"]["required"] is True
    assert call["inputs"]["probes_json"]["required"] is True
    assert call["inputs"]["host"]["required"] is True
    required_secrets = {
        "ACR_USERNAME", "ACR_PASSWORD", "SSH_DEPLOY_KEY", "KNOWN_HOSTS", "TS_AUTHKEY", "CI_TEMPLATES_PAT"
    }
    # 长期可选(#46):webhook 存 secrets 不存 vars;不设必需的理由见 test_workflow_contract.py
    optional_secrets = {"FEISHU_CI_WEBHOOK"}
    assert set(call["secrets"]) == required_secrets | optional_secrets
    for name, spec in call["secrets"].items():
        want = name not in optional_secrets
        assert spec.get("required") is want, f"{name} required must be {want}"
    assert raw["permissions"] == {"contents": "read"}
    assert raw["concurrency"]["cancel-in-progress"] is False
    assert "inputs.host" in str(raw["concurrency"]["group"])


def _assert_runner_ci_lane_contract(workflow_path: Path, job_name: str):
    raw = yaml.safe_load(workflow_path.read_text())
    trigger = raw.get("on", raw.get(True))
    runner = trigger["workflow_call"]["inputs"]["runner"]
    assert runner["type"] == "string"
    assert runner["required"] is False
    assert runner["default"] == "self"

    runs_on = raw["jobs"][job_name]["runs-on"]
    m = re.fullmatch(
        r"\$\{\{\s*inputs\.runner\s*==\s*'self'\s*&&\s*fromJSON\('([^']+)'\)\s*\|\|\s*fromJSON\('([^']+)'\)\s*\}\}",
        runs_on,
    )
    assert m is not None, f"unexpected runs-on expression: {runs_on!r}"
    self_labels = json.loads(m.group(1))
    hosted_labels = json.loads(m.group(2))
    assert len(self_labels) == 4
    assert set(self_labels) == {"self-hosted", "linux", "x64", "ci"}
    assert "codex" not in self_labels
    assert hosted_labels == ["ubuntu-latest"]
    return runner


def test_release_runner_input_and_hosted_fallback_contract():
    runner = _assert_runner_ci_lane_contract(WORKFLOW, "release")
    description = runner["description"]
    assert "self-hosted/linux/x64/ci" in description
    assert "codex" not in description
    assert "hosted" in description
    assert "ubuntu-latest" in description


def test_build_deploy_runner_input_and_ci_lane_contract():
    # #101: tests/test_workflow_contract.py 已超 800 行 ratchet，两条模板的
    # self-hosted `ci` lane runs-on 契约共用本 helper 收口在此文件校验。
    build_deploy = WORKFLOW.with_name("build-deploy.yml")
    runner = _assert_runner_ci_lane_contract(build_deploy, "build-deploy")
    description = runner["description"]
    assert "self-hosted,linux,x64,ci" in description
    assert "codex" not in description


def test_release_tailscale_connects_only_for_hosted_runner():
    raw, _ = load()
    tailscale = next(
        step for step in raw["jobs"]["release"]["steps"]
        if step.get("name") == "Connect to Tailscale"
    )
    assert tailscale["if"] == "inputs.runner == 'hosted'"


def test_release_workflow_pins_actions_and_has_atomic_build_gate():
    text = WORKFLOW.read_text()
    assert "actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5" in text
    assert "tailscale/github-action@4e4c49acaa9818630ce0bd7a564372c17e33fb4d" in text
    assert "normalize_release.py" in text
    assert "push_to_acr.sh" in text
    assert "release_deploy.sh" in text
    assert "D3_RELEASE_TAG" in text
    assert "255" in text
    assert "ssh " in text


def test_ci_templates_checkout_uses_org_repo_path_not_legacy_personal_path():
    # 2026-07-24 parity with build-deploy.yml: the repo's real address is
    # zlxlabs/ci-templates (per git remote); the legacy personal path
    # zj1123581321/ci-templates only still works via GitHub's repo-transfer
    # redirect. If that old username is ever re-registered by someone else,
    # this checkout step would pull attacker-controlled code while the job
    # already holds 6 deploy secrets. Pin to the org path, not the redirect.
    text = WORKFLOW.read_text()
    assert "zj1123581321" not in text, "legacy personal repo path must not reappear"
    assert "repository: zlxlabs/ci-templates" in text


def test_ci_templates_checkout_does_not_pass_dead_pat_token():
    # 2026-07-24 parity with build-deploy.yml: ci-templates is a public repo
    # now (gh api confirms visibility=public; the legacy personal path is a
    # redirect onto the same repo id). CI_TEMPLATES_PAT went dead when the
    # repo moved to the org -- a request bearing an invalid token gets a 401
    # from GitHub even for a public repo, and git falls back to an
    # interactive username prompt, which fails non-interactively (canary run
    # 30094192249: "could not read Username ... terminal prompts disabled").
    # A public repo checkout needs no token at all; the default github.token
    # is enough. CI_TEMPLATES_PAT stays declared in the workflow_call secrets
    # contract (the whole fleet's callers still pass it explicitly, see
    # test_release_workflow_contract_and_declared_secrets) -- only this step stops
    # consuming it. Dropping it from the contract is a v2 decision (see
    # docs/BACKLOG.md).
    text = WORKFLOW.read_text()
    assert "token: ${{ secrets.CI_TEMPLATES_PAT }}" not in text, (
        "the ci-templates checkout step must not pass the dead PAT token — "
        "the repo is public now, the default github.token is enough"
    )
    assert "CI_TEMPLATES_PAT" in text


def test_release_transfer_paths_are_run_unique_and_failure_notify_is_fail_open():
    text = WORKFLOW.read_text()
    assert "GITHUB_RUN_ID" in text and "GITHUB_RUN_ATTEMPT" in text
    assert "/tmp/release_deploy.sh" not in text
    assert "/tmp/d3-release.manifest" not in text
    assert "rm -f" in text
    assert "if: failure()" in text
    assert "continue-on-error: true" in text
    # #46 起 webhook 只读 secrets:vars 不被 Actions 打码,会把完整 URL 写进每次部署日志。
    # TITLE_PREFIX 不是凭据,继续留在 vars。
    assert "secrets.FEISHU_CI_WEBHOOK" in text
    assert "vars.FEISHU_CI_WEBHOOK" not in text
    assert "vars.FEISHU_CI_TITLE_PREFIX" in text
    assert "transport_nonce" in text
    assert "${transport_attempt}" in text


def test_release_remote_paths_derive_from_repo_identity_not_just_run_id():
    # P1-1: GITHUB_RUN_ID is only guaranteed unique within a single repo, and this
    # workflow's concurrency group is per-repo too. If the same host is deployed to
    # by two different service repos concurrently, colliding run ids could make one
    # repo's remote manifest/script clobber the other's. The remote path must also
    # be anchored in repo identity (GITHUB_REPOSITORY), not just run id/attempt.
    text = WORKFLOW.read_text()
    assert "GITHUB_REPOSITORY" in text
    assert "repo_slug" in text

    idx_repo_slug_def = text.index("repo_slug=")
    idx_release_base_def = text.index("release_base=")
    assert idx_repo_slug_def < idx_release_base_def, (
        "repo_slug must be derived before release_base is assembled from it"
    )

    # release_base's own assignment line must fold in repo_slug so everything
    # downstream (transport_nonce, remote_manifest, remote_script) inherits it
    # without having to change more than the two validation regexes.
    line_end = text.index("\n", idx_release_base_def)
    release_base_line = text[idx_release_base_def:line_end]
    assert "repo_slug" in release_base_line

    # transport_nonce is built from release_base, and remote_manifest/remote_script
    # are built from transport_nonce — confirm that chain is intact.
    idx_nonce_def = text.index("transport_nonce=")
    nonce_line_end = text.index("\n", idx_nonce_def)
    nonce_line = text[idx_nonce_def:nonce_line_end]
    assert "release_base" in nonce_line

    assert 'remote_manifest="/tmp/d3-release-${transport_nonce}' in text
    assert 'remote_script="/tmp/d3-release-${transport_nonce}' in text


def test_release_rc3_after_prior_transport_failure_defers_with_uncertainty_warning():
    # 2026-07-24 subtractive refactor (mirrors build-deploy.yml): dropped the
    # post-255 auto-promotion machine -- pre_good baseline capture, remote_good
    # recheck of the canonical last_good_release, the __unknown__ sentinel, and
    # the three-way promotion condition (hardened across R5/R6/P2 review
    # rounds). The proof conditions themselves (historical same-value false
    # positives, unobtainable-baseline semantics, a rollback-manifest race) kept
    # getting punched full of holes across review -- upkeep outweighed the
    # value. The honest semantics now: once this run has seen a 255, remote
    # state is inherently uncertain, so rc=3 always defers; the only thing that
    # changes is an extra "state uncertain" warning, never a promotion to
    # success.
    text = WORKFLOW.read_text()

    # the auto-promotion machine must be gone entirely -- no baseline/recheck
    # variables, no unknown-sentinel, no read of the canonical commit point.
    assert "pre_good" not in text, "post-255 baseline capture must be gone"
    assert "remote_good" not in text, "post-255 remote recheck must be gone"
    assert "__unknown__" not in text, "the baseline-unknown sentinel must be gone"
    assert ".deploy-state/release/last_good_release" not in text, (
        "the rc=3 recheck reading the canonical last_good_release must be gone"
    )
    assert "_qdir" not in text, (
        "the %q-escaped DEPLOY_DIR token that only served the deleted recheck "
        "must be gone too (deploy_once()'s own %q-escaped remote_cmd/"
        "cleanup_remote_cmd variables are unrelated and must remain untouched)"
    )

    # had_transport_failure tracking is preserved: initialised before the loop,
    # set only once rc==255 is confirmed. This is the signal the honest warning
    # still depends on -- it is not part of what got torn out.
    idx_init = text.index("had_transport_failure=0")
    idx_rc3 = text.index('"$rc" -eq 3')
    idx_rc_ne_255 = text.index('"$rc" -ne 255')
    idx_set = text.index("had_transport_failure=1")
    assert idx_init < idx_rc3, "had_transport_failure must be initialised before the loop"
    assert idx_rc_ne_255 < idx_set, "had_transport_failure=1 must be set on the confirmed-255 path"

    # the honest warning is the core of the new semantics: say "uncertain"
    # instead of quietly promoting to success.
    assert (
        "::warning::transport was interrupted earlier in this run; remote state "
        "may have advanced beyond what 'deferred' implies" in text
    ), "the honest uncertainty warning must remain after dropping auto-promotion"

    # regression guard: deferred (busy_deferred) must still exist as the (only)
    # outcome.
    assert "busy_deferred=true" in text, "rc=3 must still fall through to deferred"


def test_release_checkouts_do_not_persist_credentials_and_ci_templates_leaves_build_context():
    # P1-B (codex review) parity with build-deploy.yml: actions/checkout
    # defaults to persist-credentials: true (writes the CI_TEMPLATES_PAT into
    # .git/config), and .ci-templates sits inside this job's build context —
    # a caller Dockerfile's `COPY . .` would bake the PAT and the private
    # ci-templates source into the image pushed to ACR. Both checkouts must
    # disable credential persistence, and ci-templates must move out of the
    # build context before any build step runs, with all later references
    # (normalize_release.py, push_to_acr.sh, push_alias_to_acr.sh,
    # release_deploy.sh) following it to $RUNNER_TEMP.
    text = WORKFLOW.read_text()
    assert text.count("persist-credentials: false") >= 2, (
        "both the caller-repo and ci-templates checkout steps must set "
        "persist-credentials: false"
    )
    assert 'mv .ci-templates "$RUNNER_TEMP/ci-templates"' in text, (
        "ci-templates must be moved out of the build_context (.) after checkout"
    )
    assert ".ci-templates/scripts/" not in text, (
        "no step may reference ci-templates scripts at their original "
        "in-build-context path once the relocation step exists — every "
        "reference must go through $RUNNER_TEMP/ci-templates/scripts/"
    )
    for script in (
        "normalize_release.py",
        "push_to_acr.sh",
        "push_alias_to_acr.sh",
        "release_deploy.sh",
    ):
        assert f"$RUNNER_TEMP/ci-templates/scripts/{script}" in text, (
            f"{script} must be invoked from $RUNNER_TEMP/ci-templates/scripts/"
        )

    idx_mv = text.index("mv .ci-templates")
    idx_normalize = text.index("normalize_release.py")
    assert idx_mv < idx_normalize, (
        "ci-templates must be relocated before the first step that uses its scripts"
    )


def test_run_steps_do_not_directly_expand_inputs():
    # P1-A (codex review round 5) parity with build-deploy.yml: GitHub Actions
    # substitutes ${{ }} expressions into `run:` text via plain textual
    # replacement before the shell ever sees it -- not shell variable
    # injection, a text splice. If the substituted value contains a newline,
    # whatever follows the substitution point on that line (even inside a
    # shell comment) becomes a new, literally-executed shell command, and by
    # this point in the job the runner already holds ACR/SSH credentials.
    # `inputs.*` values must be routed through the step's `env:` mapping and
    # referenced as "$VAR" instead of being spliced directly into run: text.
    #
    # This lane was already clean of `${{ secrets. }}` splices in run: text
    # (secrets go through env: throughout) -- the assertion below is a
    # regression guard added for parity with build-deploy.yml's equivalent
    # test, not a fix.
    raw, _ = load()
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
    # P1-B (codex review round 5) parity with build-deploy.yml: an ssh_user
    # starting with '-' makes the assembled "${SSH_USER}@${DEPLOY_HOST}:path"
    # argument itself start with '-', which scp/ssh parse as a command-line
    # option rather than a user@host target -- double-quoting does not stop
    # this, since the problem is scp/ssh's own option parsing. Both values
    # must be regex-validated before their first use in deploy_once().
    text = WORKFLOW.read_text()
    assert 'SSH_USER" =~' in text, (
        "ssh_user must be regex-validated against a safe charset before use"
    )
    assert 'DEPLOY_HOST" =~' in text, (
        "host must be regex-validated against a safe charset before use"
    )


def test_orphaned_remote_files_cleaned_up_on_scp_failure():
    # P2-B (codex review round 5): remote_manifest/remote_script are local
    # variables inside deploy_once(), keyed by transport_attempt/
    # transport_nonce, so every retry uses a fresh nonce and never overwrites
    # or reclaims a prior failed attempt's files. If either scp fails, the
    # remote script never gets a chance to run at all -- its own cleanup trap
    # never installs -- so nothing else will ever remove those /tmp paths.
    # A best-effort ssh rm -f cleanup, covering the remote script, always-sent
    # library, manifest and optional tar, must cover each possible scp failure.
    text = WORKFLOW.read_text()
    assert "cleanup_remote_cmd" in text, (
        "deploy_once() must build a reusable best-effort remote cleanup command"
    )
    assert "rm -f -- %q %q %q %q" in text, (
        "the cleanup command must %q-escape every exact remote path, matching this "
        "function's existing printf %q discipline"
    )
    assert text.count('"$cleanup_remote_cmd"') == 4, (
        "the cleanup command must be invoked at exactly the four possible scp "
        "transport-failure points inside deploy_once(): script, library, "
        "manifest, and optional files tar -- and nowhere else (see "
        "test_ssh_255_does_not_race_remote_rollback_cleanup for why the "
        "ssh_rc==255 branch must NOT also invoke it)"
    )


def test_ssh_255_does_not_race_remote_rollback_cleanup():
    # Codex review round 7 (P2-B-2): round 5's fix (e1688ba) also invoked
    # cleanup_remote_cmd from the ssh_rc==255 branch, reasoning that ssh
    # transport failure meant the remote script "never got a chance to run".
    # That premise is wrong for this branch specifically: all required scp
    # transfers already succeeded by the time ssh_rc is checked, so release_deploy.sh
    # was shipped and launched. rc=255 only means this SSH connection lost
    # the transport before the remote exit status made it back -- if that
    # happens while the remote script is mid-flight, OpenSSH sends it SIGHUP,
    # which release_deploy.sh traps (on_signal()/PENDING_SIGNAL) instead of
    # dying on, taking a rollback-without-promotion path that re-reads
    # $RELEASE_MANIFEST to compare image sets (the R4 guard) before touching
    # anything. Deleting remote_manifest from the workflow side right after
    # ssh_rc==255 races that read: if the rm -f wins, load_manifest sees a
    # missing file, the R4 guard reads that as an image-set change, and the
    # remote script refuses to roll back at all -- worse than the orphaned
    # /tmp file this cleanup was meant to prevent. So this branch must NOT
    # invoke the cleanup; only release_deploy.sh's own EXIT trap may remove
    # the shipped script/library/manifest/tar paths after launch.
    text = WORKFLOW.read_text()
    start = text.index('local ssh_rc=$?')
    end = text.index('return "$ssh_rc"\n          }', start)
    branch_text = text[start:end]
    assert "cleanup_remote_cmd" not in branch_text, (
        "the code path after `local ssh_rc=$?` (covering the ssh_rc==255 "
        "case) must not invoke cleanup_remote_cmd -- doing so races the "
        "remote script's own HUP-triggered rollback, which needs "
        "$RELEASE_MANIFEST to still exist to compare image sets before it "
        "will roll back"
    )
    assert 'if [[ "$ssh_rc" -eq 255 ]]; then' not in text, (
        "the ssh_rc==255 special case must be removed entirely, not just "
        "its cleanup call -- deploy_once() should fall through to a bare "
        "`return \"$ssh_rc\"` for every ssh outcome"
    )


def test_release_busy_lock_and_compose_identity_contract():
    raw, trigger = load()
    assert trigger["workflow_call"]["inputs"]["busy_lock_file"]["default"] == ""
    assert trigger["workflow_call"]["inputs"]["busy_lock_timeout"]["default"] == "600"
    text = WORKFLOW.read_text()
    assert "BUSY_LOCK_FILE" in text and "BUSY_LOCK_TIMEOUT" in text
    assert "push_alias_to_acr.sh" in text
    assert "config" in (text + (WORKFLOW.parents[2] / "scripts" / "release_deploy.sh").read_text())
    assert "images" in (text + (WORKFLOW.parents[2] / "scripts" / "release_deploy.sh").read_text())
    assert "busy_deferred" in text
    assert "FEISHU_CI_TITLE_PREFIX" in text
    assert "json.dumps" in text


def test_release_healthcheck_inputs_and_quoted_env_contract():
    raw, trigger = load()
    inputs = trigger["workflow_call"]["inputs"]
    expected_defaults = {
        "healthcheck_retries": "5",
        "healthcheck_interval": "3",
        "healthcheck_warmup": "5",
    }
    for name, default in expected_defaults.items():
        assert name in inputs
        assert inputs[name]["type"] == "string"
        assert inputs[name]["required"] is False
        assert inputs[name]["default"] == default

    text = WORKFLOW.read_text()
    remote_start = text.index("printf -v remote_cmd")
    remote_end = text.index('ssh "${SSH_OPTS[@]}" "${SSH_USER}@${DEPLOY_HOST}" "$remote_cmd"', remote_start)
    remote_cmd = text[remote_start:remote_end]
    assert (
        "HEALTHCHECK_RETRIES=%q HEALTHCHECK_INTERVAL=%q HEALTHCHECK_WARMUP=%q"
        in remote_cmd
    )
    for env_name, input_name in (
        ("HEALTHCHECK_RETRIES", "healthcheck_retries"),
        ("HEALTHCHECK_INTERVAL", "healthcheck_interval"),
        ("HEALTHCHECK_WARMUP", "healthcheck_warmup"),
    ):
        assert f"{env_name}: ${{{{ inputs.{input_name} }}}}" in text
        assert f'"${env_name}"' in remote_cmd


def test_release_rc4_output_and_notification_routing_contract():
    raw, _ = load()
    steps = raw["jobs"]["release"]["steps"]
    text = WORKFLOW.read_text()

    output = 'echo "rollback_unhealthy=true" >> "$GITHUB_OUTPUT"'
    idx_non255 = text.index('if [[ "$rc" -ne 255 ]]; then')
    idx_output = text.index(output, idx_non255)
    idx_exit = text.index('exit "$rc"', idx_non255)
    assert idx_non255 < idx_output < idx_exit
    assert text.count(output) == 1

    # release notify 路由条件与字段契约在 tests/test_release_notify_contract.py。
    names = {step.get("name") for step in steps}
    assert "release busy defer 通知 (deferred, fail-open)" not in names
    assert "release reconcile 失败通知 (P0, fail-open)" in names
    assert "release rollback unhealthy 通知 (P0, fail-open)" in names
    assert "release failure 通知 (P0, fail-open)" in names


def test_release_output_write_failures_do_not_skip_failure_exit():
    text = WORKFLOW.read_text()
    start = text.index('if [[ "$rc" -ne 255 ]]; then')
    end = text.index('had_transport_failure=1', start)
    branch = text[start:end]
    assert (
        'echo "deploy_rc=${rc}" >> "$GITHUB_OUTPUT" || '
        'echo "::warning::'
    ) in branch
    assert (
        'echo "rollback_unhealthy=true" >> "$GITHUB_OUTPUT" || '
        'echo "::warning::'
    ) in branch
    assert (
        'echo "busy_deferred=true" >> "$GITHUB_OUTPUT" || '
        'echo "::warning::'
    ) in branch
    assert (
        'echo "reconcile_failed=true" >> "$GITHUB_OUTPUT" || '
        'echo "::warning::'
    ) in branch
    assert branch.index("::error::release deploy failed") < branch.index('exit "$rc"')
    assert branch.index("::error::release image reconcile assertion failed") < branch.index('exit "$rc"')


def test_oneshot_services_input_declared_with_empty_default():
    _, trigger = load()
    spec = trigger["workflow_call"]["inputs"]["oneshot_services"]
    assert spec["type"] == "string"
    assert spec["required"] is False
    assert spec["default"] == ""


def test_oneshot_services_remote_cmd_is_quoted_and_passed_through():
    text = WORKFLOW.read_text()
    assert "ONESHOT_SERVICES: ${{ inputs.oneshot_services }}" in text
    remote_start = text.index("printf -v remote_cmd")
    remote_end = text.index('ssh "${SSH_OPTS[@]}" "${SSH_USER}@${DEPLOY_HOST}" "$remote_cmd"', remote_start)
    remote_cmd = text[remote_start:remote_end]
    assert "ONESHOT_SERVICES=%q" in remote_cmd
    assert '"$ONESHOT_SERVICES"' in remote_cmd


def _reconcile_step(raw):
    return next(
        step for step in raw["jobs"]["release"]["steps"]
        if step.get("name", "").startswith("Reconcile deployed release images")
    )


def test_release_normalize_step_exports_image_names_for_reconcile():
    raw, _ = load()
    normalize = next(
        step for step in raw["jobs"]["release"]["steps"]
        if step.get("name") == "Validate and normalize release declaration"
    )
    assert normalize.get("id") == "normalize"
    run = normalize["run"]
    assert 'awk -F\'\\t\' \'$1=="image"{print $2}\'' in run
    assert 'image_names=' in run
    assert '"$GITHUB_OUTPUT"' in run


def test_release_post_deploy_image_reconciliation_is_success_only_and_skips_busy_deferred():
    raw, _ = load()
    steps = raw["jobs"]["release"]["steps"]
    deploy_index = next(i for i, step in enumerate(steps) if step.get("id") == "deploy")
    reconcile_index = next(
        i for i, step in enumerate(steps)
        if step.get("name", "").startswith("Reconcile deployed release images")
    )
    reconcile = steps[reconcile_index]
    assert reconcile_index == deploy_index + 1
    assert reconcile["if"] == "failure() && steps.deploy.outputs.reconcile_failed == 'true'"
    deploy_run = steps[deploy_index]["run"]
    assert 'elif [[ "$rc" -eq 5 ]]; then' in deploy_run
    assert "reconcile_failed=true" in deploy_run
    assert deploy_run.index('elif [[ "$rc" -eq 5 ]]; then') < deploy_run.index(
        "reconcile_failed=true"
    )


def test_release_image_reconciliation_uses_per_image_two_stage_contract():
    raw, _ = load()
    thin = _reconcile_step(raw)["run"]
    assert "printf -v RECONCILE_COMMAND" not in thin and "bash -s" not in thin and "ssh " not in thin
    assert "release image reconcile assertion failed" in thin
    script = SCRIPT.read_text()
    after_do_release = script[script.index("do_release\nrc=$?"):]
    assert "reconcile_release_images" in after_do_release
    assert after_do_release.index("reconcile_release_images") < after_do_release.index("flock -u 9")
    assert "${IMAGE_NAME}:latest" not in script
    assert 'RECONCILE_CMD_TIMEOUT="${RECONCILE_CMD_TIMEOUT:-60}"' in script
    assert "reconcile_docker()" in script
    assert 'reconcile_docker image inspect "${ACR_REGISTRY}/${ACR_NAMESPACE}/${image_name}:${D3_RELEASE_TAG}"' in script
    assert "compose_list_services" in script
    assert "ps -a --format '{{.Service}}\\t{{.Image}}'" in script
    assert "IFS=$'\\t' read -r map_svc map_img" in script
    assert "service_images_map" in script
    assert "could not list compose service images" in script
    assert 'config --images "$svc"' not in script
    header_contract = (
        "# manifest.  This host-side code intentionally has no jq/Python dependency."
    )
    assert "python3" not in script.replace(header_contract, "")
    assert 'readarray -t all_services <<< "$all_services_output"' in script
    assert "readarray -t all_services < <(" not in script
    assert 'ps -q --status running' in script
    assert 'reconcile_docker inspect "$container_id" --format' in script
    assert "oneshot_svc" in script and "matched_running" in script and "::notice::" in script
    assert "release image reconcile values:" in script
    assert "expected_id=" in script and "running_ids=" in script and "rc=5" in after_do_release
    assert script.index("skip forward deploy") < script.index("release_files_deploy_current")
    assert "::error::release image reconcile mismatch" in script
    assert "::error::release image reconcile no running container" in script
    assert "last_good_release has already been promoted to this SHA" in script
    recon = script[script.index("reconcile_release_images()"):]
    assert "running_match=1" not in recon
    capture = (
        'compose_output="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$D3_RELEASE_TAG" '
        'reconcile_docker "${compose_args[@]}" ps -q --status running '
        '"${non_oneshot_services[@]}")" || compose_rc=$?'
    )
    assert script.index(capture) < script.index('if [[ "$compose_rc" -eq 0 ]]; then', script.index(capture))
    assert script.index("oneshot_svc") < script.index("ps -q --status running")
    reject = 'if [[ "${#non_oneshot_services[@]}" -eq 0 ]]; then'
    assert recon.index("non_oneshot_services=()") < recon.index(reject) < recon.index(
        "ps -a --format"
    )
    assert "oneshot_services covers every compose service" in script
    assert "only referenced by oneshot service(s)" not in script


def test_release_files_input_is_opt_in_and_normalizer_receives_caller_checkout():
    raw, trigger = load()
    spec = trigger["workflow_call"]["inputs"]["release_files_json"]
    assert spec["type"] == "string"
    assert spec["required"] is False
    assert spec["default"] == "[]"
    assert "empty disables file transfer" in spec["description"]

    steps = raw["jobs"]["release"]["steps"]
    normalize = next(step for step in steps if step.get("name") == "Validate and normalize release declaration")
    assert normalize["env"]["FILES_JSON"] == "${{ inputs.release_files_json }}"
    assert '--files-json "$FILES_JSON"' in normalize["run"]
    assert '--repo-root "$GITHUB_WORKSPACE"' in normalize["run"]
    assert '--files-tar-out "$RUNNER_TEMP/d3-release.files.tar"' in normalize["run"]
    assert normalize["run"].index('rm -f -- "$RUNNER_TEMP/d3-release.files.tar"') < normalize["run"].index("normalize_release.py")
    assert '"${{ inputs.release_files_json }}"' not in normalize["run"]
    for job in raw["jobs"].values():
        for step in job.get("steps", []):
            assert "${{ inputs.release_files_json }}" not in step.get("run", "")


@pytest.mark.parametrize("legacy_ref", [False, True])
def test_release_workflow_hands_only_current_canonical_build_args_to_push(tmp_path, legacy_ref):
    raw, _ = load()
    steps = {step["name"]: step for step in raw["jobs"]["release"]["steps"]}
    normalize = steps["Validate and normalize release declaration"]
    build = steps["Build and push each unique image artifact"]
    assert normalize["env"]["IMAGES_JSON"] == "${{ inputs.images_json }}"
    assert all("inputs.images_json" not in step.get("run", "") for step in steps.values())

    scripts = tmp_path / "ci-templates" / "scripts"
    scripts.mkdir(parents=True)
    normalizer = scripts / "normalize_release.py"
    images = valid_images()
    if legacy_ref:
        # Model a pinned CLI that predates --build-args-dir but supports the other flags.
        normalizer.write_text(
            "import runpy, sys\n"
            "if sys.argv[1:] == ['--help']:\n"
            "    print('usage: normalize_release.py --images-json IMAGES_JSON')\n"
            "    sys.exit(0)\n"
            "assert '--build-args-dir' not in sys.argv\n"
            f"runpy.run_path({str(NORMALIZER)!r}, run_name='__main__')\n"
        )
    else:
        normalizer.symlink_to(NORMALIZER)
        images[0]["build_args"] = {"NEXT_PUBLIC_API_URL": "https://public.example"}
    (scripts / "push_to_acr.sh").write_text(
        'printf "%s=%s verify=%s\\n" "$IMAGE_NAME" "${BUILD_ARGS_FILE:-}" "${VERIFY_BUILD_ARGS_LABEL:-}" '
        '>> "$RUNNER_TEMP/push.env"\n'
    )
    args_dir = tmp_path / "d3-release.build-args"
    args_dir.mkdir()
    (args_dir / "backend.args").write_text("STALE=1\n")
    env = {
        "PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"), "IMAGES_JSON": json.dumps(images),
        "PROBES_JSON": '[{"url":"http://localhost/health"}]', "FILES_JSON": "[]",
        "BUILD_ARGS_FILE": str(tmp_path / "inherited.args"),
    }
    subprocess.run(["bash", "-c", normalize["run"]], cwd=tmp_path, env=env, check=True)
    assert not (args_dir / "backend.args").exists()
    frontend_file = args_dir / "frontend.args"
    if not legacy_ref:
        assert frontend_file.read_bytes() == b"NEXT_PUBLIC_API_URL=https://public.example\n"
    subprocess.run(["bash", "-c", build["run"]], cwd=tmp_path, env=env, check=True)
    assert (tmp_path / "push.env").read_text() == (
        f"frontend={'' if legacy_ref else frontend_file} verify=1\nbackend= verify=1\n"
    )
    assert not args_dir.exists()


@pytest.mark.parametrize("failure", ["build-args-sha-mismatch", "alias-target-immutable-mismatch"])
def test_release_build_step_stops_before_tag_or_push_for_existing_artifact_conflicts(tmp_path, failure):
    steps = {step["name"]: step for step in load()[0]["jobs"]["release"]["steps"]}
    scripts = tmp_path / "ci-templates" / "scripts"
    scripts.mkdir(parents=True)
    for script in (NORMALIZER, BUILD_PUSHER, ALIAS_PUSHER):
        (scripts / script.name).symlink_to(script)

    frontend = valid_images()[0] | {"build_alias": "frontend"}
    images = [frontend, frontend | {"image_name": "worker"}]
    docker = _write_fake_docker(tmp_path, r'''case "$1" in
  image)
    if [[ "$4" == '{{.Id}}' ]]; then
      case "$5" in
        */frontend:*) echo sha256:source ;;
        */worker:*) echo sha256:other ;;
        *) exit 99 ;;
      esac
    else
      printf '%s\n' "$STORED_LABEL"
    fi ;;
  pull|tag|push) exit 0 ;;
  *) exit 99 ;;
esac
''')
    (tmp_path / "manifest-present").touch()
    env = {
        "PATH": f"{docker.parent}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path), "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"), "IMAGES_JSON": json.dumps(images),
        "PROBES_JSON": '[{"url":"http://localhost/health"}]', "FILES_JSON": "[]",
        "ACR_REGISTRY": "registry.example", "ACR_NAMESPACE": "namespace", "GIT_SHA": "abc123",
        "DOCKER_BIN": "docker", "STORED_LABEL": "a" * 64 if failure == "build-args-sha-mismatch" else "",
    }
    normalize = steps["Validate and normalize release declaration"]["run"]
    subprocess.run(["bash", "-c", normalize], env=env, cwd=tmp_path, check=True)
    assert (tmp_path / "d3-release.builds").read_bytes() == (
        b"D3_RELEASE_BUILDS=1\nbuild\tfrontend\t.\tDockerfile\tfrontend\tfrontend,worker\n"
    )
    assert not (tmp_path / "d3-release.build-args" / "frontend.args").exists()

    build = steps["Build and push each unique image artifact"]["run"]
    result = subprocess.run(["bash", "-c", build], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert failure in result.stderr
    source = "registry.example/namespace/frontend:abc123"
    target = "registry.example/namespace/worker:abc123"
    expected = [
        ["manifest", "inspect", source], ["pull", source],
        ["image", "inspect", "--format", '{{index .Config.Labels "io.zlxlabs.build_args_sha256"}}', source],
    ]
    if failure == "alias-target-immutable-mismatch":
        expected += [
            ["image", "inspect", "--format", "{{.Id}}", source], ["manifest", "inspect", target],
            ["pull", target], ["image", "inspect", "--format", "{{.Id}}", target],
        ]
    assert _all_recorded_argv(tmp_path)[3:] == expected


def test_release_ci_templates_ref_defaults_to_template_major():
    """F4: an @v2 caller that omits ci_templates_ref must not check out v1 scripts.

    The workflow_call default is what GitHub substitutes, and the checkout step
    consumes that input directly.
    """
    _, trigger = load()
    spec = trigger["workflow_call"]["inputs"]["ci_templates_ref"]
    assert spec["required"] is False
    assert spec["default"] == "v2"
    checkout = next(
        step for step in load()[0]["jobs"]["release"]["steps"]
        if step.get("name") == "Checkout ci-templates (release scripts)"
    )
    assert checkout["with"]["ref"] == "${{ inputs.ci_templates_ref }}"


def test_release_files_tar_is_optional_fourth_transfer_after_always_sent_library():
    # 主脑本反馈（2026-11-09）裁决覆盖设计第 7 节第 5 条：即使
    # release_files_json 为 []，也 scp 脚本 + release_files.sh + manifest；只不产生、不传 tar。
    text = WORKFLOW.read_text()
    deploy = next(
        step for step in load()[0]["jobs"]["release"]["steps"]
        if step.get("id") == "deploy"
    )
    run = deploy["run"]
    assert 'remote_files_lib="/tmp/d3-release-${transport_nonce}.files.sh"' in run
    assert 'remote_files_tar="/tmp/d3-release-${transport_nonce}.files.tar"' in run
    deploy_script_scp = run.index('scp "${SSH_OPTS[@]}" "$RUNNER_TEMP/ci-templates/scripts/release_deploy.sh"')
    library_scp = run.index('scp "${SSH_OPTS[@]}" "$RUNNER_TEMP/ci-templates/scripts/release_files.sh"')
    manifest_scp = run.index('scp "${SSH_OPTS[@]}" "$RUNNER_TEMP/d3-release.manifest"')
    tar_branch = run.index('if [[ -f "$RUNNER_TEMP/d3-release.files.tar" ]]; then')
    assert deploy_script_scp < library_scp < manifest_scp < tar_branch
    assert 'if [[ -f "$RUNNER_TEMP/d3-release.files.tar" ]]; then' in run
    assert 'scp "${SSH_OPTS[@]}" "$RUNNER_TEMP/d3-release.files.tar"' in run
    assert run.count('scp "${SSH_OPTS[@]}"') == 4
    assert '"${SSH_USER}@${DEPLOY_HOST}:${remote_files_lib}"' in run
    assert '"${SSH_USER}@${DEPLOY_HOST}:${remote_files_tar}"' in run
    assert "RELEASE_FILES_LIB=%q" in run
    assert "RELEASE_FILES_TAR=%q" in run
    assert "rm -f -- %q %q %q %q" in run
    assert 'rm -f -- "$RUNNER_TEMP/d3-release.manifest" "$RUNNER_TEMP/d3-release.builds" "$RUNNER_TEMP/d3-release.files.tar"' in run
    assert "*files.tar" not in run
    assert "${{ inputs.release_files_json }}" not in run
    assert "remote_files" in text


# --- local registry (#132): same resolution as build-deploy.yml, passed only to push_to_acr.sh ---
# The resolve_registry step is the producer that serializes local_registry into GITHUB_OUTPUT.
# Tests below execute that script and assert the bytes, then assert the build step hands the
# resolved value to push_to_acr.sh without rewriting alias targets onto the local registry.


def _release_step_by_id(raw, step_id):
    return next(
        step for step in raw["jobs"]["release"]["steps"] if step.get("id") == step_id
    )


def _parse_github_output(text):
    result = {}
    for line in text.splitlines():
        name, _, value = line.partition("=")
        result[name] = value
    return result


def _run_release_resolve_registry(step, input_local_registry, input_runner, var_local_registry, tmp_path):
    output_path = tmp_path / "resolve_registry_output"
    completed = subprocess.run(
        ["bash", "-c", step["run"]],
        text=True,
        capture_output=True,
        env=os.environ | {
            "INPUT_LOCAL_REGISTRY": input_local_registry,
            "INPUT_RUNNER": input_runner,
            "VAR_LOCAL_REGISTRY": var_local_registry,
            "GITHUB_OUTPUT": str(output_path),
        },
        check=False,
    )
    parsed = _parse_github_output(output_path.read_text()) if output_path.exists() else {}
    return completed, parsed, output_path


def _single_image_workflow():
    raw = yaml.safe_load(WORKFLOW.with_name("build-deploy.yml").read_text())
    return raw, raw.get("on", raw.get(True))


def test_release_local_registry_input_is_build_side_only():
    """Release keeps the input but does not describe a remote pull (#153).

    The resolution rules stay aligned with the single-image lane. The
    description must not: release deploys always pull ACR, and saying
    otherwise is what sent operators looking for a pull that never happens.
    """
    release = load()[1]["workflow_call"]["inputs"]["local_registry"]
    single = _single_image_workflow()[1]["workflow_call"]["inputs"]["local_registry"]
    assert release["required"] is False
    assert release["default"] == ""
    assert release["type"] == "string"
    assert {key: value for key, value in release.items() if key != "description"} == {
        key: value for key, value in single.items() if key != "description"
    }
    description = release["description"]
    assert "build-cache and image-copy" in description
    assert "always pulls from ACR" in description
    assert "primary push/pull" not in description


def test_release_remote_cmd_does_not_forward_local_registry():
    """The host command keeps pulling ACR; LOCAL_REGISTRY stays on the builder (#153)."""
    text = WORKFLOW.read_text()
    remote_start = text.index("printf -v remote_cmd")
    remote_end = text.index(
        'ssh "${SSH_OPTS[@]}" "${SSH_USER}@${DEPLOY_HOST}" "$remote_cmd"', remote_start
    )
    remote_cmd = text[remote_start:remote_end]
    assert "LOCAL_REGISTRY" not in remote_cmd


def test_release_lane_does_not_grow_single_image_only_inputs():
    """The input gap is deliberate, not a missed copy (#156).

    Irreversible releases use oneshot_services. There is no rollback_safety
    switch, no deferred replay, no success receipt, and no GitHub Environment
    on this lane. Adding one of these names back without a release-side
    design should fail here before a caller starts depending on it.
    """
    inputs = load()[1]["workflow_call"]["inputs"]
    for name in ("rollback_safety", "deferred_deploy", "notify_on_success", "environment"):
        assert name not in inputs
    assert "oneshot_services" in inputs
    readme = (WORKFLOW.parents[2] / "README.md").read_text()
    for name in ("rollback_safety", "deferred_deploy", "notify_on_success", "environment"):
        assert name in readme
    assert "不提供" in readme
    assert "remote_cmd" in readme and "LOCAL_REGISTRY" in readme


def test_release_resolve_registry_step_matches_single_image_lane():
    release = _release_step_by_id(load()[0], "resolve_registry")
    single = next(
        step for step in _single_image_workflow()[0]["jobs"]["build-deploy"]["steps"]
        if step.get("id") == "resolve_registry"
    )
    assert release["env"] == {
        "INPUT_LOCAL_REGISTRY": "${{ inputs.local_registry }}",
        "INPUT_RUNNER": "${{ inputs.runner }}",
        "VAR_LOCAL_REGISTRY": "${{ vars.LOCAL_REGISTRY }}",
    }
    assert release["env"] == single["env"]
    assert release["run"] == single["run"]


@pytest.mark.parametrize(
    ("explicit", "runner", "variable", "expected"),
    [
        ("off", "self", "var.example:5001", ""),
        ("none", "self", "var.example:5001", ""),
        ("explicit.example:5001", "self", "var.example:5001", "explicit.example:5001"),
        ("", "self", "var.example:5001", "var.example:5001"),
        ("", "self", "", ""),
        ("", "hosted", "var.example:5001", ""),
    ],
)
def test_release_resolve_registry_writes_github_output(explicit, runner, variable, expected, tmp_path):
    step = _release_step_by_id(load()[0], "resolve_registry")
    completed, parsed, output_path = _run_release_resolve_registry(
        step, explicit, runner, variable, tmp_path
    )
    assert completed.returncode == 0, completed.stderr
    assert output_path.read_bytes() == f"local_registry={expected}\n".encode()
    assert parsed["local_registry"] == expected


@pytest.mark.parametrize(
    "bad", ["registry.example:5001\nevil=1", "registry.example:5001\rinjected=1"]
)
def test_release_resolve_registry_rejects_newline_in_output(bad, tmp_path):
    step = _release_step_by_id(load()[0], "resolve_registry")
    completed, parsed, output_path = _run_release_resolve_registry(step, "", "self", bad, tmp_path)
    assert completed.returncode != 0
    assert "::error::" in completed.stdout + completed.stderr
    assert not output_path.exists()
    assert "local_registry" not in parsed
    assert "evil" not in parsed and "injected" not in parsed


def test_release_build_step_passes_resolved_local_registry_to_push_to_acr_only(tmp_path):
    build = next(
        step for step in load()[0]["jobs"]["release"]["steps"]
        if step.get("name") == "Build and push each unique image artifact"
    )
    assert build["env"]["LOCAL_REGISTRY"] == "${{ steps.resolve_registry.outputs.local_registry }}"
    run = build["run"]
    # Alias publication stays on ACR. Do not splice LOCAL_REGISTRY into alias targets.
    assert "LOCAL_REGISTRY" not in run
    assert 'source="${ACR_REGISTRY}/${ACR_NAMESPACE}/${canonical}:${GIT_SHA}"' in run
    assert 'target="${ACR_REGISTRY}/${ACR_NAMESPACE}/${image_name}:${GIT_SHA}"' in run

    scripts = tmp_path / "ci-templates" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "push_to_acr.sh").write_text(
        'printf "LOCAL_REGISTRY=%s\nIMAGE_NAME=%s\n" "${LOCAL_REGISTRY-UNSET}" "$IMAGE_NAME" '
        '>> "$RUNNER_TEMP/push.seen"\n'
    )
    (scripts / "push_alias_to_acr.sh").write_text(
        'printf "ALIAS %s %s\n" "$SOURCE_IMAGE" "$TARGET_IMAGE" >> "$RUNNER_TEMP/alias.seen"\n'
    )
    (tmp_path / "d3-release.builds").write_bytes(
        b"D3_RELEASE_BUILDS=1\n"
        b"build\tfrontend\t.\tDockerfile\tfrontend\tfrontend\n"
    )
    (tmp_path / "d3-release.build-args").mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "RUNNER_TEMP": str(tmp_path),
        "ACR_REGISTRY": "registry.example",
        "ACR_NAMESPACE": "namespace",
        "GIT_SHA": "abc123",
        "DOCKER_BIN": "docker",
        "LOCAL_REGISTRY": "var.example:5001",
    }
    subprocess.run(["bash", "-c", run], env=env, cwd=tmp_path, check=True)
    assert (tmp_path / "push.seen").read_text() == (
        "LOCAL_REGISTRY=var.example:5001\nIMAGE_NAME=frontend\n"
    )
    assert not (tmp_path / "alias.seen").exists()
