"""#143/#145/#149/#151/#155: locale stem, rc severity, hidden webhook, install docs."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from test_converge import (
    CONVERGE_SH,
    FEISHU_WEBHOOK,
    WECOM_WEBHOOK,
    _base_env,
    _curl_argv,
    _event_kinds,
    _event_rows,
    _install_fake_script,
    _intent_path,
    _load_intent,
    _run_converge,
    write_intent,
)
from test_deferred_intent import sanitize_deploy_dir
from test_pull_and_deploy import REPO_ROOT, _write_exec

NON_ASCII_DIR = "/opt/\u670d\u52a1"


def _rewrite_curl(env: dict, body: str, *, http: str = "200", rc: int = 0) -> None:
    """Record argv and stdin, and write one response body to the -o target."""
    argv_log = env["_CURL_ARGV"]
    stdin_log = str(Path(argv_log).with_name("curl.stdin"))
    Path(stdin_log).write_text("")
    env["_CURL_STDIN"] = stdin_log
    quoted_body = json.dumps(body)
    _write_exec(
        Path(env["CURL_BIN"]),
        "#!/bin/bash\n"
        f"printf '%s\\n' \"$@\" >> {json.dumps(argv_log)}\n"
        f"cat >> {json.dumps(stdin_log)}\n"
        "out=''\n"
        "prev=''\n"
        "for arg in \"$@\"; do\n"
        "  if [ \"$prev\" = -o ]; then out=$arg; fi\n"
        "  prev=$arg\n"
        "done\n"
        "if [ -n \"$out\" ] && [ \"$out\" != /dev/null ]; then\n"
        f"  printf '%s' {quoted_body} > \"$out\"\n"
        "fi\n"
        f"printf '%s' {json.dumps(http)}\n"
        f"exit {rc}\n",
    )


def _abandon_during_replay(env: dict, rc: int) -> None:
    intent_path = _intent_path(env)
    _install_fake_script(
        env,
        rc=rc,
        extra=(
            "python3 - " + json.dumps(str(intent_path)) + " <<'PY'\n"
            "import pathlib, sys\n"
            "path = pathlib.Path(sys.argv[1])\n"
            "text = path.read_text()\n"
            "old = '\"status\":\"running\"'\n"
            "new = '\"status\":\"abandoned\"'\n"
            "assert old in text, text\n"
            "path.write_text(text.replace(old, new, 1))\n"
            "PY"
        ),
    )


def test_non_ascii_stem_matches_under_utf8_and_env_i_replay(tmp_path):
    """UTF-8 admission and the env -i replay must name the same intent file."""
    env = _base_env(tmp_path)
    env["DEPLOY_DIR"] = NON_ASCII_DIR
    env["LC_ALL"] = "C.UTF-8"
    env["LANG"] = "zh_CN.UTF-8"
    write_intent(env)

    expected = sanitize_deploy_dir(NON_ASCII_DIR)
    assert "_" * 6 in expected
    assert _intent_path(env).name == f"{expected}.json"
    logs = _install_fake_script(env, rc=0)

    replay = dict(env)
    replay.pop("LC_ALL", None)
    replay.pop("LANG", None)
    replay.pop("LC_CTYPE", None)
    res = subprocess.run(
        ["env", "-i", *[f"{key}={value}" for key, value in replay.items()], "bash", str(CONVERGE_SH)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert _load_intent(env)["status"] == "deployed"
    assert _run_count_path(logs) == 1


def _run_count_path(logs: dict) -> int:
    path = logs["runs_log"]
    if not path.is_file():
        return 0
    return len(path.read_text().splitlines())


def test_rc4_and_rc5_alert_p0_without_claiming_rollback(tmp_path):
    for rc, marker in ((4, "回滚未证"), (5, "镜像身份未证")):
        sub = tmp_path / f"rc{rc}"
        sub.mkdir()
        env = _base_env(sub)
        write_intent(env)
        _install_fake_script(env, rc=rc)
        res = _run_converge(env)
        assert res.returncode == 0, res.stdout + res.stderr
        assert _load_intent(env)["status"] == "failed"
        argv = _curl_argv(env)
        assert "P0" in argv
        assert marker in argv
        assert "已自动回滚" not in argv
        assert "P1" not in argv


def test_rc1_still_alerts_p1_claiming_rollback(tmp_path):
    env = _base_env(tmp_path)
    write_intent(env)
    _install_fake_script(env, rc=1)
    res = _run_converge(env)
    assert res.returncode == 0, res.stdout + res.stderr
    argv = _curl_argv(env)
    assert "P1" in argv
    assert "已自动回滚" in argv
    assert "P0" not in argv


@pytest.mark.parametrize("rc", [1, 4, 5, 6, 127])
def test_nonzero_rc_does_not_cover_abandoned(tmp_path, rc):
    """Non-zero replay never overwrites abandoned, always logs failed-ignored, and still alerts except rc=6."""
    env = _base_env(tmp_path)
    write_intent(env)
    _abandon_during_replay(env, rc)
    res = _run_converge(env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _load_intent(env)["status"] == "abandoned"
    rows = _event_rows(env)
    attempt_idx = [row["event"] for row in rows].index("attempt")
    tail = rows[attempt_idx + 1 :]
    assert len(tail) == 1, rows
    assert tail[0]["event"] == "failed-ignored"
    assert tail[0]["rc"] == rc
    assert tail[0]["status"] == "abandoned"
    argv = _curl_argv(env)
    if rc == 6:
        assert argv.strip() == ""
    elif rc in (4, 5):
        assert "P0" in argv
        assert "P1" not in argv
        assert "已自动回滚" not in argv
        assert "意图状态已被人工改为 abandoned，未覆盖" in argv
    else:
        assert "P1" in argv
        assert "P0" not in argv
        assert "意图状态已被人工改为 abandoned，未覆盖" in argv


@pytest.mark.parametrize(
    "rc,replay_status,expect_status,expect_event,expect_severity",
    [
        (0, "running", "deployed", "deployed", None),
        (0, "abandoned", "deployed", "deployed", None),
        (1, "running", "failed", "failed", "P1"),
        (1, "abandoned", "abandoned", "failed-ignored", "P1"),
        (3, "running", "pending", "deferred", None),
        (3, "abandoned", "abandoned", "deferred-ignored", None),
        (4, "running", "failed", "failed", "P0"),
        (4, "abandoned", "abandoned", "failed-ignored", "P0"),
        (5, "running", "failed", "failed", "P0"),
        (5, "abandoned", "abandoned", "failed-ignored", "P0"),
        (6, "running", "failed", "failed", "P1"),
        (6, "abandoned", "abandoned", "failed-ignored", None),
        (7, "running", "failed", "failed", "P1"),
        (7, "abandoned", "abandoned", "failed-ignored", "P1"),
        (127, "running", "failed", "failed", "P1"),
        (127, "abandoned", "abandoned", "failed-ignored", "P1"),
    ],
)
def test_post_replay_outcome_matrix(
    tmp_path, rc, replay_status, expect_status, expect_event, expect_severity
):
    """Matrix locking status ownership, single terminal event, and severity mapping."""
    env = _base_env(tmp_path)
    write_intent(env)
    if replay_status == "abandoned":
        _abandon_during_replay(env, rc)
    else:
        _install_fake_script(env, rc=rc)
    res = _run_converge(env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _load_intent(env)["status"] == expect_status

    rows = _event_rows(env)
    attempt_idx = [row["event"] for row in rows].index("attempt")
    tail = rows[attempt_idx + 1 :]
    assert len(tail) == 1, rows
    assert tail[0]["event"] == expect_event
    assert tail[0]["rc"] == rc
    if expect_event.endswith("-ignored"):
        assert tail[0]["status"] == replay_status

    argv = _curl_argv(env)
    if expect_severity is None:
        assert argv.strip() == ""
    else:
        assert expect_severity in argv
        assert "http://" not in argv and "https://" not in argv
        if expect_severity == "P0":
            assert "P1" not in argv
            assert "已自动回滚" not in argv
            assert ("回滚未证" if rc == 4 else "镜像身份未证") in argv
        else:
            assert "P0" not in argv
        if replay_status == "abandoned":
            assert f"意图状态已被人工改为 {replay_status}，未覆盖" in argv


def test_curl_argv_hides_url_and_api_error_skips_alert_stamp(tmp_path):
    cases = (
        (WECOM_WEBHOOK, '{"errcode":45009}', "errcode=45009"),
        (FEISHU_WEBHOOK, '{"code":19021}', "code=19021"),
        (FEISHU_WEBHOOK, '{"errcode":0}', "code=missing"),
        (WECOM_WEBHOOK, '{"errcode":false}', "errcode=false"),
        (FEISHU_WEBHOOK, "", "code=invalid"),
        (FEISHU_WEBHOOK, "not-json", "code=invalid"),
        (FEISHU_WEBHOOK, '{"code":0.0}', "code=invalid"),
        (FEISHU_WEBHOOK, '{"StatusCode":1}', "StatusCode=1"),
    )
    for index, (webhook, body, marker) in enumerate(cases):
        label = re.sub(r"[^A-Za-z0-9]+", "-", marker).strip("-")
        sub = tmp_path / f"{index}-{label}"
        sub.mkdir()
        env = _base_env(sub, webhook=webhook)
        env["CONVERGE_NOW"] = "1700000000"
        write_intent(env)
        path = _intent_path(env)
        text = path.read_text().replace(
            '"created_at":"', '"created_at":"1990-01-01T00:00:00Z","_created_at":"', 1
        )
        path.write_text(text)
        _install_fake_script(env, rc=3)
        _rewrite_curl(env, body)
        before = path.read_text()
        res = _run_converge(env)
        assert res.returncode == 0, res.stdout + res.stderr
        argv = _curl_argv(env)
        stdin = Path(env["_CURL_STDIN"]).read_text()
        visible = res.stdout + res.stderr + argv
        assert webhook not in visible
        assert "http://" not in argv
        assert "https://" not in argv
        assert f'url = "{webhook}"' in stdin
        assert "--config" in argv
        # curl only skips ~/.curlrc when -q is the first argument (it may carry -v/--trace).
        assert argv.splitlines()[0] == "-q"
        if body:
            assert body not in res.stdout + res.stderr
        assert marker in res.stderr
        assert "alert-throttled" not in _event_kinds(env)
        assert '"last_alert_at":null' in path.read_text()
        assert path.read_text() != before


def test_zero_business_code_stamps_last_alert(tmp_path):
    cases = (
        (WECOM_WEBHOOK, '{"errcode":0,"errmsg":"ok"}'),
        (FEISHU_WEBHOOK, '{"code":0,"msg":"ok"}'),
        (FEISHU_WEBHOOK, '{"StatusCode":0}'),
    )
    for index, (webhook, body) in enumerate(cases):
        sub = tmp_path / f"{index}-{webhook.split('/')[2]}"
        sub.mkdir()
        env = _base_env(sub, webhook=webhook)
        env["CONVERGE_NOW"] = "1700000000"
        write_intent(env)
        path = _intent_path(env)
        text = path.read_text().replace(
            '"created_at":"', '"created_at":"1990-01-01T00:00:00Z","_created_at":"', 1
        )
        path.write_text(text)
        _install_fake_script(env, rc=3)
        _rewrite_curl(env, body)
        res = _run_converge(env)
        assert res.returncode == 0, res.stdout + res.stderr
        intent = _load_intent(env)
        assert intent["status"] == "pending"
        assert intent["last_alert_at"] is not None
        assert "alert-throttled" in _event_kinds(env)
        assert webhook not in res.stdout + res.stderr
        assert body not in res.stdout + res.stderr
        assert "http://" not in _curl_argv(env)
        assert "https://" not in _curl_argv(env)


def _install_block(readme: Path, marker: str) -> str:
    text = readme.read_text()
    match = re.search(r"```bash\n(.*?)```", text, re.S)
    assert match, readme
    block = match.group(1)
    assert marker in block
    return block


def test_curl_config_escapes_quote_and_rejects_newline(tmp_path):
    quoted = 'https://open.feishu.cn/open-apis/bot/v2/hook/a"b\\c'
    (tmp_path / "quoted").mkdir()
    env = _base_env(tmp_path / "quoted", webhook=quoted)
    write_intent(env)
    _install_fake_script(env, rc=1)
    _rewrite_curl(env, '{"code":1}')
    res = _run_converge(env)
    assert res.returncode == 0, res.stdout + res.stderr
    argv = _curl_argv(env)
    stdin = Path(env["_CURL_STDIN"]).read_text()
    assert quoted not in argv
    assert "http://" not in argv and "https://" not in argv
    assert 'url = "https://open.feishu.cn/open-apis/bot/v2/hook/a\\"b\\\\c"' in stdin
    assert quoted not in res.stdout + res.stderr

    broken = tmp_path / "newline"
    broken.mkdir()
    env = _base_env(broken, webhook="https://open.feishu.cn/hook/ok\nbad")
    write_intent(env)
    _install_fake_script(env, rc=1)
    res = _run_converge(env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _curl_argv(env).strip() == ""
    assert "[converge] notify: invalid-webhook" in res.stderr
    assert "https://open.feishu.cn/hook/ok" not in res.stdout + res.stderr


def test_install_docs_create_owned_private_parents_before_binary():
    converge = _install_block(
        REPO_ROOT / "scripts" / "converge" / "README.md", ".d3-converge"
    )
    assert 'install -d -o "$ssh_user" -g "$ssh_user" -m 700' in converge
    for directory in (
        '"${home}/.d3-converge"',
        '"${home}/.d3-converge/bin"',
        '"${home}/.d3-converge/intents"',
        '"${home}/.d3-converge/scripts"',
    ):
        assert directory in converge
    assert "install -D" not in converge
    assert converge.index("install -d") < converge.index(
        'scripts/converge/converge.sh "${home}/.d3-converge/bin/converge.sh"'
    )

    host_gc = _install_block(REPO_ROOT / "scripts" / "host-gc" / "README.md", ".d3-host-gc")
    assert 'install -d -o "$ssh_user" -g "$ssh_user" -m 700' in host_gc
    assert '"${home}/.d3-host-gc"' in host_gc
    assert '"${home}/.d3-host-gc/bin"' in host_gc
    assert "install -D" not in host_gc
    assert host_gc.index("install -d") < host_gc.index(
        'scripts/host-gc/docker-image-gc.sh "${home}/.d3-host-gc/bin/docker-image-gc.sh"'
    )


def test_install_d_mode_is_inherited_only_when_each_parent_is_named(tmp_path):
    """GNU install -D leaves caller-owned 0755 parents; explicit -d -m 700 does not."""
    src = tmp_path / "tool.sh"
    src.write_text("#!/bin/sh\nexit 0\n")
    implicit = tmp_path / "implicit"
    subprocess.run(
        ["install", "-m", "755", "-D", str(src), str(implicit / "parent" / "bin" / "tool.sh")],
        check=True,
    )
    assert stat.S_IMODE((implicit / "parent").stat().st_mode) == 0o755
    assert stat.S_IMODE((implicit / "parent" / "bin").stat().st_mode) == 0o755
    assert (implicit / "parent").stat().st_uid == os.getuid()

    explicit = tmp_path / "explicit"
    chain = [
        explicit / "home",
        explicit / "home" / ".d3-converge",
        explicit / "home" / ".d3-converge" / "bin",
        explicit / "home" / ".d3-converge" / "intents",
        explicit / "home" / ".d3-converge" / "scripts",
    ]
    subprocess.run(["install", "-d", "-m", "700", *[str(path) for path in chain]], check=True)
    for path in chain:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700, path

    nested = tmp_path / "nested-only" / "a" / "b" / "c"
    subprocess.run(["install", "-d", "-m", "700", str(nested)], check=True)
    assert stat.S_IMODE((tmp_path / "nested-only").stat().st_mode) == 0o755
    assert stat.S_IMODE(nested.stat().st_mode) == 0o700
