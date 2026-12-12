"""Producer-boundary tests for scripts/set-fleet-secrets.sh."""
from __future__ import annotations

import ctypes
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

# 在父进程模块级预绑定 libc，避免 preexec_fn（fork 后、exec 前）里再 dlopen。
# prctl 是变参函数，必须显式声明 5 个参数类型，否则高位垃圾值会让 option 变成非法值。
if sys.platform == "linux":
    _LIBC = ctypes.CDLL(None, use_errno=True)
    _LIBC.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    _LIBC.prctl.restype = ctypes.c_int

    class _CapHeader(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

    class _CapData(ctypes.Structure):
        _fields_ = [
            ("effective", ctypes.c_uint32),
            ("permitted", ctypes.c_uint32),
            ("inheritable", ctypes.c_uint32),
        ]

    _LIBC.capget.argtypes = [ctypes.POINTER(_CapHeader), ctypes.POINTER(_CapData)]
    _LIBC.capget.restype = ctypes.c_int
    _LIBC.capset.argtypes = [ctypes.POINTER(_CapHeader), ctypes.POINTER(_CapData)]
    _LIBC.capset.restype = ctypes.c_int


def _drop_dac_caps() -> None:
    """Drop CAP_DAC_OVERRIDE(1) and CAP_DAC_READ_SEARCH(2) across ambient/inh/bset/eff/perm."""
    # 1. Clear ambient capabilities (PR_CAP_AMBIENT=47, PR_CAP_AMBIENT_CLEAR_ALL=4)
    _LIBC.prctl(47, 4, 0, 0, 0)
    # 2. Clear DAC bits from inheritable (critical when container runtime has non-zero CapInh)
    hdr = _CapHeader(0x20080522, 0)  # _LINUX_CAPABILITY_VERSION_3
    data = (_CapData * 2)()
    if _LIBC.capget(hdr, data) != 0:
        raise OSError(ctypes.get_errno(), "capget failed")
    mask = ~((1 << 1) | (1 << 2)) & 0xFFFFFFFF
    data[0].inheritable &= mask
    if _LIBC.capset(hdr, data) != 0:
        raise OSError(ctypes.get_errno(), "capset(inheritable) failed")
    # 3. Drop DAC bits from bounding set (PR_CAPBSET_DROP=24) so root execve cannot regain them
    for cap in (1, 2):
        if _LIBC.prctl(24, cap, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            if not ((data[0].effective | data[0].permitted | data[0].inheritable) & (1 << cap)):
                continue
            raise OSError(err, f"PR_CAPBSET_DROP({cap}) failed")
    # 4. Drop DAC bits from current effective/permitted set
    data[0].effective &= mask
    data[0].permitted &= mask
    if _LIBC.capset(hdr, data) != 0:
        raise OSError(ctypes.get_errno(), "capset(effective/permitted) failed")


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "set-fleet-secrets.sh"
ENV_USER = "ENV_SENTINEL_ACR_USER_should_never_leak"
ENV_PASS = "ENV_SENTINEL_ACR_PASS_should_never_leak"
ENV_PAT = "ENV_SENTINEL_GH_PAT_should_never_leak"
ENV_TS = "ENV_SENTINEL_TS_AUTHKEY_should_never_leak"
ACR_USER = "INFISICAL_ACR_USER_s3ntinel"
ACR_PASS = "INFISICAL_ACR_PASS_s3ntinel"
KNOWN = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKEKNOWNHOSTS_s3ntinel"
SSH_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "FAKE_SSH_KEY_s3ntinel\n-----END OPENSSH PRIVATE KEY-----\n"
)
UA_ID = "fake-ua-client-id-s3ntinel"
UA_SECRET = "fake-ua-client-secret-s3ntinel"
UA_TOKEN = "fake-ua-login-token-s3ntinel"
ENV_SENTS = (ENV_USER, ENV_PASS, ENV_PAT, ENV_TS)
VALUE_SENTS = ENV_SENTS + (ACR_USER, ACR_PASS, KNOWN, "FAKE_SSH_KEY_s3ntinel", UA_TOKEN)
INFISICAL_FLAGS = (
    "--projectId", "b0467d60-36b6-49a2-858c-c2bb82cc633e",
    "--env", "dev", "--path", "/ci-templates", "--format", "json",
)


def _secret_item(key: str, value: str) -> dict:
    return {
        "_id": f"id-{key}",
        "key": key,
        "value": value,
        "type": "shared",
        "secretPath": "/ci-templates",
    }


def _export_list(*pairs: tuple[str, str]) -> list[dict]:
    return [_secret_item(k, v) for k, v in pairs]


def _exec(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def sentinel_dotenv():
    path = REPO_ROOT / ".env"
    existed, previous = path.exists(), path.read_bytes() if path.exists() else None
    path.write_text(
        f"ACR_USERNAME={ENV_USER}\nACR_PASSWORD={ENV_PASS}\n"
        f"GH_PAT_TOKEN={ENV_PAT}\nTS_AUTHKEY={ENV_TS}\n"
    )
    try:
        yield path
    finally:
        path.write_bytes(previous) if existed else path.unlink(missing_ok=True)


def _invoke(
    tmp_path: Path,
    payload,
    extra: dict[str, str] | None = None,
    *,
    repo_args: list[str] | None = None,
    key_text: str | None = None,
    key_name: str = "id_ed25519",
    key_mode: int | None = None,
    plant_home_key: bool = False,
    drop_dac_override: bool = False,
):
    bindir, cap = tmp_path / "bin", tmp_path / "capture"
    bindir.mkdir()
    cap.mkdir()
    body = json.dumps(payload, separators=(",", ":"))
    _exec(bindir / "infisical", (
        "#!/bin/bash\nset -euo pipefail\n"
        f"cap={shlex.quote(str(cap))}\n"
        'n=$(($(cat "$cap/inf-n" 2>/dev/null || echo 0)+1)); echo "$n" > "$cap/inf-n"\n'
        'python3 -c \'import json,sys; json.dump(sys.argv[2:], open(sys.argv[1],"w"))\' '
        '"$cap/inf-argv-$n.json" "$@"\n'
        'if [ "${1:-}" = login ]; then printf "%s" '
        f"{shlex.quote(UA_TOKEN)}; exit 0; fi\n"
        f"printf '%s' {shlex.quote(body)}\n"
    ))
    _exec(bindir / "gh", (
        "#!/bin/bash\nset -euo pipefail\n"
        f"cap={shlex.quote(str(cap))}\n"
        'n=$(($(cat "$cap/n" 2>/dev/null || echo 0)+1)); echo "$n" > "$cap/n"\n'
        'python3 -c \'import json,sys; json.dump(sys.argv[2:], open(sys.argv[1],"w"))\' '
        '"$cap/argv-$n.json" "$@"\ncat > "$cap/stdin-$n.bin"\n'
    ))
    _exec(bindir / "ssh-keyscan", f"#!/bin/bash\nprintf '%s\\n' {shlex.quote(KNOWN)}\n")
    key = tmp_path / key_name
    key.write_text(SSH_KEY if key_text is None else key_text)
    if key_mode is not None:
        key.chmod(key_mode)
    home = tmp_path / "home"
    home.mkdir()
    if plant_home_key:
        ssh_dir = home / ".ssh"
        ssh_dir.mkdir()
        (ssh_dir / "id_ed25519").write_text(SSH_KEY)
    if repo_args is None:
        repo_args = ["owner/demo-repo", str(key)]
    script_to_run, preexec = SCRIPT, None
    if drop_dac_override:
        # 去掉 DAC 绕过能力后，工作区若是异 UID 的 0750/0700 bind mount 会读不到 SCRIPT，
        # 所以先把脚本复制进 tmp_path 再执行（cwd 在 preexec_fn 之前 chdir，不受影响）。
        script_to_run = tmp_path / "set-fleet-secrets.sh"
        shutil.copyfile(SCRIPT, script_to_run)
        script_to_run.chmod(0o755)
        preexec = _drop_dac_caps
        if os.geteuid() == 0:
            # 前置探针：root 下 0000 私钥必须真的不可读，否则大声报错，绝不 pytest.skip。
            subprocess.run(
                ["bash", "-c", 'test ! -r "$1"', "_", str(key)],
                preexec_fn=preexec, check=True,
            )
    result = subprocess.run(
        ["bash", str(script_to_run), *repo_args],
        cwd=str(REPO_ROOT), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={
            "PATH": f"{bindir}:/usr/bin:/bin:/usr/local/bin", "HOME": str(home),
            "DEPLOY_HOST_IP": "192.0.2.1", "LC_ALL": "C", **(extra or {}),
        }, check=False, preexec_fn=preexec,
    )
    calls = []
    nfile = cap / "n"
    if nfile.exists():
        for i in range(1, int(nfile.read_text().strip()) + 1):
            argv = json.loads((cap / f"argv-{i}.json").read_text())
            calls.append((argv, (cap / f"stdin-{i}.bin").read_bytes()))
    inf_calls = []
    inf_n = cap / "inf-n"
    if inf_n.exists():
        for i in range(1, int(inf_n.read_text().strip()) + 1):
            inf_calls.append(json.loads((cap / f"inf-argv-{i}.json").read_text()))
    return result, calls, inf_calls


def _no_values(*texts: str) -> None:
    blob = "\n".join(texts)
    for sentinel in VALUE_SENTS:
        assert sentinel not in blob


def _assert_secrets_via_stdin(calls):
    sets = {argv[2]: (argv, stdin) for argv, stdin in calls
            if len(argv) >= 3 and argv[:2] == ["secret", "set"]}
    expected = {
        "ACR_USERNAME": ACR_USER.encode(), "ACR_PASSWORD": ACR_PASS.encode(),
        "KNOWN_HOSTS": KNOWN.encode(), "SSH_DEPLOY_KEY": SSH_KEY.encode(),
    }
    for name, value in expected.items():
        argv, stdin = sets[name]
        assert "--body" not in argv
        joined = "\0".join(argv)
        for sentinel in VALUE_SENTS:
            assert sentinel not in joined
        assert stdin == value
    assert "CI_TEMPLATES_PAT" not in sets and "TS_AUTHKEY" not in sets
    for argv, stdin in calls:
        for sentinel in ENV_SENTS:
            assert sentinel.encode() not in stdin
            assert sentinel not in " ".join(argv)


def test_stdin_not_argv_and_dotenv_ignored(tmp_path, sentinel_dotenv):
    result, calls, inf_calls = _invoke(
        tmp_path,
        _export_list(("ACR_USERNAME", ACR_USER), ("ACR_PASSWORD", ACR_PASS)),
        {"INFISICAL_TOKEN": "fake-infisical-token-s3ntinel"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(inf_calls) == 1
    inf_argv = inf_calls[0]
    assert inf_argv[0] == "export"
    for flag in INFISICAL_FLAGS:
        assert flag in inf_argv
    assert ACR_PASS not in inf_argv and ACR_USER not in inf_argv
    _assert_secrets_via_stdin(calls)


def test_missing_infisical_auth_fails_without_values(tmp_path, sentinel_dotenv):
    result, calls, inf_calls = _invoke(
        tmp_path,
        _export_list(("ACR_USERNAME", ACR_USER), ("ACR_PASSWORD", ACR_PASS)),
    )
    assert result.returncode != 0
    assert "ACR_USERNAME" in result.stderr and "INFISICAL_TOKEN" in result.stderr
    _no_values(result.stderr, result.stdout)
    assert calls == []
    assert inf_calls == []


def test_missing_acr_key_fails_without_values(tmp_path, sentinel_dotenv):
    result, calls, _ = _invoke(
        tmp_path,
        _export_list(("ACR_USERNAME", ACR_USER)),
        {"INFISICAL_TOKEN": "fake-infisical-token-s3ntinel"},
    )
    assert result.returncode != 0
    assert "ACR_PASSWORD" in result.stderr and "INFISICAL_TOKEN" in result.stderr
    for sentinel in (ACR_USER, ACR_PASS, ENV_USER, ENV_PASS):
        assert sentinel not in result.stderr and sentinel not in result.stdout
    assert calls == []


def test_dict_export_shape_is_rejected(tmp_path, sentinel_dotenv):
    result, calls, _ = _invoke(
        tmp_path,
        {"ACR_USERNAME": ACR_USER, "ACR_PASSWORD": ACR_PASS},
        {"INFISICAL_TOKEN": "fake-infisical-token-s3ntinel"},
    )
    assert result.returncode != 0
    assert "JSON 数组" in result.stderr
    _no_values(result.stderr, result.stdout)
    assert calls == []


def test_universal_auth_logs_in_then_exports(tmp_path, sentinel_dotenv):
    result, calls, inf_calls = _invoke(
        tmp_path,
        _export_list(("ACR_USERNAME", ACR_USER), ("ACR_PASSWORD", ACR_PASS)),
        {
            "INFISICAL_UNIVERSAL_AUTH_CLIENT_ID": UA_ID,
            "INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET": UA_SECRET,
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(inf_calls) == 2
    login_argv, export_argv = inf_calls
    assert login_argv[0] == "login"
    assert "--method=universal-auth" in login_argv
    assert f"--client-id={UA_ID}" in login_argv
    assert f"--client-secret={UA_SECRET}" in login_argv
    assert ACR_PASS not in login_argv and UA_TOKEN not in login_argv
    assert export_argv[0] == "export"
    for flag in INFISICAL_FLAGS:
        assert flag in export_argv
    assert "--token" not in export_argv
    assert UA_TOKEN not in export_argv
    assert UA_SECRET not in export_argv
    _assert_secrets_via_stdin(calls)
    for argv, stdin in calls:
        assert UA_SECRET.encode() not in stdin
        assert UA_TOKEN.encode() not in stdin
        assert UA_SECRET not in " ".join(argv)
        assert UA_TOKEN not in " ".join(argv)
    assert UA_SECRET not in result.stderr and UA_TOKEN not in result.stderr
    assert UA_SECRET not in result.stdout and UA_TOKEN not in result.stdout


@pytest.mark.parametrize("args", [["owner/demo-repo"], ["owner/demo-repo", ""]])
def test_missing_key_arg_ignores_default_private_key(tmp_path, sentinel_dotenv, args):
    """缺第二参数时失败，即使 HOME/.ssh/id_ed25519 存在也不调用 gh。"""
    result, calls, inf_calls = _invoke(
        tmp_path,
        _export_list(("ACR_USERNAME", ACR_USER), ("ACR_PASSWORD", ACR_PASS)),
        {"INFISICAL_TOKEN": "fake-infisical-token-s3ntinel"},
        repo_args=args,
        plant_home_key=True,
    )
    assert result.returncode != 0
    assert "用法" in result.stderr
    assert calls == []
    assert inf_calls == []


def test_explicit_dedicated_key_bytes_are_stored(tmp_path, sentinel_dotenv):
    """第二参数指向专用私钥时，写入的是该文件字节，不是个人默认私钥。"""
    dedicated = "DEDICATED_DEPLOY_KEY_s3ntinel_not_personal\n"
    result, calls, _ = _invoke(
        tmp_path,
        _export_list(("ACR_USERNAME", ACR_USER), ("ACR_PASSWORD", ACR_PASS)),
        {"INFISICAL_TOKEN": "fake-infisical-token-s3ntinel"},
        key_text=dedicated,
        key_name="svc_deploy_ed25519",
        plant_home_key=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    ssh_calls = [
        stdin for argv, stdin in calls
        if len(argv) >= 3 and argv[:2] == ["secret", "set"] and argv[2] == "SSH_DEPLOY_KEY"
    ]
    assert ssh_calls == [dedicated.encode()]
    assert "svc_deploy_ed25519" in result.stdout
    assert "id_ed25519" not in result.stdout


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="capability drop helper is Linux-only",
)
def test_unreadable_key_exits_before_gh(tmp_path, sentinel_dotenv):
    result, calls, inf_calls = _invoke(
        tmp_path,
        _export_list(("ACR_USERNAME", ACR_USER), ("ACR_PASSWORD", ACR_PASS)),
        {"INFISICAL_TOKEN": "fake-infisical-token-s3ntinel"},
        key_mode=0,
        drop_dac_override=True,
        plant_home_key=True,
    )
    assert result.returncode != 0
    assert "找不到 SSH 私钥" in result.stderr
    assert calls == []
    assert inf_calls == []


def test_directory_key_path_exits_before_gh(tmp_path, sentinel_dotenv):
    """ssh_key_path 指向目录时，无论是否 root 都稳定拒绝且不调用 gh。"""
    key_dir = tmp_path / "not-a-file-dir"
    key_dir.mkdir()
    result, calls, inf_calls = _invoke(
        tmp_path,
        _export_list(("ACR_USERNAME", ACR_USER), ("ACR_PASSWORD", ACR_PASS)),
        {"INFISICAL_TOKEN": "fake-infisical-token-s3ntinel"},
        repo_args=["owner/demo-repo", str(key_dir)],
        plant_home_key=True,
    )
    assert result.returncode != 0
    assert "找不到 SSH 私钥" in result.stderr
    assert calls == []
    assert inf_calls == []
