"""Wave 1d contracts: file modes (#142), root-only compose (#148), rc=1 vs rc=4 (#154)."""

import hashlib
import io
import json
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

from test_release_config_files import mock_file_install_docker
from test_release_deploy import base, mock_curl, mock_curl_sequence, run, write_exec

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build-deploy-release.yml"
COMPOSE_V1 = b"services:\n  frontend: {}\n  backend: {}\n"


def _case_env(tmp_path: Path, name: str):
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    return root, *base(root)


def _normalize_release_files(root: Path, sha: str, specs: list[tuple[str, bytes, int]]):
    src = root / f"caller-{sha}"
    for relpath, content, mode in specs:
        target = src / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(mode)
    manifest_path = root / f"{sha}.manifest"
    tar_path = root / f"{sha}.files.tar"
    result = subprocess.run(
        [
            "python3", str(REPO_ROOT / "scripts" / "normalize_release.py"),
            "--images-json", json.dumps([
                {"image_name": "frontend", "build_context": ".", "dockerfile": "Dockerfile"},
                {"image_name": "backend", "build_context": ".", "dockerfile": "Dockerfile"},
            ]),
            "--probes-json", json.dumps([
                {"url": "http://localhost/frontend", "expect_status": 200},
            ]),
            "--files-json", json.dumps([relpath for relpath, _, _ in specs]),
            "--repo-root", str(src),
            "--files-tar-out", str(tar_path),
            "--manifest-out", str(manifest_path),
            "--builds-out", str(root / f"{sha}.builds"),
        ],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return manifest_path, tar_path


def _write_ustar(path: Path, members: list[tuple[str, bytes, int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as archive:
        for relpath, content, mode in members:
            info = tarfile.TarInfo(relpath)
            info.size = len(content)
            info.mode = mode
            archive.addfile(info, io.BytesIO(content))


def _classify_workflow_rc(tmp_path: Path, rc: int) -> dict[str, str]:
    text = WORKFLOW.read_text()
    start = text.index('if [[ "$rc" -ne 255 ]]; then')
    end = text.index("had_transport_failure=1", start)
    branch = text[start:end]
    gh_out = tmp_path / f"gh-out-{rc}.txt"
    gh_out.write_text("")
    script = f"set -u\nrc={rc}\nhad_transport_failure=0\nGITHUB_OUTPUT='{gh_out}'\n{branch}"
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert res.returncode == rc, res.stdout + res.stderr
    return dict(line.split("=", 1) for line in gh_out.read_text().splitlines() if "=" in line)


def _deploy_managed_v1(tmp_path: Path, name: str, specs: list[tuple[str, bytes, int]], bound_rel: str):
    root, env, log = _case_env(tmp_path, name)
    deploy = Path(env["DEPLOY_DIR"])
    for relpath, _, _ in specs:
        (deploy / relpath).parent.mkdir(parents=True, exist_ok=True)
    m1, t1 = _normalize_release_files(root, "abc123456789", specs)
    env.update(RELEASE_MANIFEST=str(m1), RELEASE_FILES_TAR=str(t1))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str((deploy / bound_rel).resolve()),
        compose_file=root / "compose-env.log",
    )
    res = run(env)
    assert res.returncode == 0, res.stdout + res.stderr
    return root, env, log, deploy, res.stdout + res.stderr


def test_executable_0755_file_preserved_across_pack_install_verify_and_rollback(tmp_path):
    entry_v1 = b"#!/bin/sh\nexec app v1\n"
    conf_v1 = b"worker_processes 1;\n"
    root, env, _, deploy, out1 = _deploy_managed_v1(
        tmp_path,
        "exec-preserve",
        [
            ("docker-compose.yml", COMPOSE_V1, 0o644),
            ("bin/entrypoint.sh", entry_v1, 0o755),
            ("nginx/nginx.conf", conf_v1, 0o644),
        ],
        "nginx/nginx.conf",
    )
    live_entry = deploy / "bin" / "entrypoint.sh"
    live_conf = deploy / "nginx" / "nginx.conf"
    assert stat.S_IMODE(live_entry.stat().st_mode) == 0o755
    assert stat.S_IMODE((deploy / "docker-compose.yml").stat().st_mode) == 0o644
    assert stat.S_IMODE(live_conf.stat().st_mode) == 0o644
    assert "[release][config-verify] path=bin/entrypoint.sh " in out1
    assert " mode=0755 result=ok" in out1

    m2, t2 = _normalize_release_files(root, "def567890123", [
        ("docker-compose.yml", COMPOSE_V1 + b"# v2\n", 0o644),
        ("bin/entrypoint.sh", b"#!/bin/sh\nexec app v2\n", 0o644),
        ("nginx/nginx.conf", b"worker_processes 2;\n", 0o644),
    ])
    env.update(
        D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(m2),
        RELEASE_FILES_TAR=str(t2), HEALTHCHECK_RETRIES="1",
    )
    mock_curl_sequence(Path(env["CURL_BIN"]), ["500", "200"])

    second = run(env)
    out2 = second.stdout + second.stderr
    assert second.returncode == 1, out2
    assert "[release][config-rollback] sha=abc123456789 result=restored" in out2
    assert live_entry.read_bytes() == entry_v1
    assert stat.S_IMODE(live_entry.stat().st_mode) == 0o755
    assert live_conf.read_bytes() == conf_v1
    assert stat.S_IMODE(live_conf.stat().st_mode) == 0o644


@pytest.mark.parametrize("orig_mode,tampered_mode", [(0o755, 0o644), (0o644, 0o755)])
def test_live_file_mode_tampering_triggers_verify_mismatch_and_rollback(
    tmp_path, orig_mode, tampered_mode
):
    entry_v1 = b"#!/bin/sh\nexec v1\n"
    root, env, _, deploy, _ = _deploy_managed_v1(
        tmp_path,
        f"tamper-{orig_mode:04o}",
        [
            ("docker-compose.yml", COMPOSE_V1, 0o644),
            ("bin/entrypoint.sh", entry_v1, orig_mode),
        ],
        "bin/entrypoint.sh",
    )
    live_entry = deploy / "bin" / "entrypoint.sh"
    m2, t2 = _normalize_release_files(root, "def567890123", [
        ("docker-compose.yml", COMPOSE_V1, 0o644),
        ("bin/entrypoint.sh", b"#!/bin/sh\nexec v2\n", orig_mode),
    ])
    env.update(D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(m2), RELEASE_FILES_TAR=str(t2))
    tamper_once = root / "tamper-once"
    write_exec(
        Path(env["CURL_BIN"]),
        f'''#!/bin/bash
if [ ! -e "{tamper_once}" ]; then chmod {tampered_mode:04o} "{live_entry}"; touch "{tamper_once}"; fi
printf '200'
''',
    )

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert f"expected_mode={orig_mode:04o} actual_mode={tampered_mode:04o} result=mismatch" in out
    assert "::error::release config verify mismatch" in out
    assert "[release][config-rollback] sha=abc123456789 result=restored" in out
    assert live_entry.read_bytes() == entry_v1
    assert stat.S_IMODE(live_entry.stat().st_mode) == orig_mode
    assert (Path(env["STATE_DIR"]) / "last_good_release").read_text().splitlines()[0] == "abc123456789"


def test_load_manifest_accepts_4col_modes_and_rejects_invalid_modes_or_extra_columns(tmp_path):
    _deploy_managed_v1(
        tmp_path,
        "valid-4col",
        [
            ("docker-compose.yml", COMPOSE_V1, 0o644),
            ("bin/start.sh", b"#!/bin/sh\nexit 0\n", 0o755),
        ],
        "bin/start.sh",
    )

    sha_hex = "a" * 64
    bad_cases = [
        (f"file\tdocker-compose.yml\t{sha_hex}\t0600", "invalid file mode in manifest"),
        (f"file\tdocker-compose.yml\t{sha_hex}\t644", "invalid file mode in manifest"),
        (f"file\tdocker-compose.yml\t{sha_hex}\t", "invalid file mode in manifest"),
        (f"file\tdocker-compose.yml\t\t{sha_hex}", "invalid file sha256 in manifest"),
        (f"file\tdocker-compose.yml\t{sha_hex}\t0644\textra", "invalid file record column count"),
        ("image\tfrontend\tfrontend\textra", "unexpected extra column in image record"),
        ("image\tfrontend\tfrontend\t", "unexpected extra column in image record"),
        ("image\t\tfrontend\tfrontend", "unexpected extra column in image record"),
        ("probe\thttp://localhost/health\t200\textra", "unexpected extra column in probe record"),
        ("probe\thttp://localhost/health\t200\t", "unexpected extra column in probe record"),
        ("D3_RELEASE_MANIFEST=1\t", "unexpected extra column in manifest header"),
    ]
    for idx, (bad_line, expected_err) in enumerate(bad_cases):
        case_root, bad_env, bad_log = _case_env(tmp_path, f"bad-{idx}")
        lines = [
            "D3_RELEASE_MANIFEST=1",
            "image\tfrontend\tfrontend",
            "probe\thttp://localhost/health\t200",
        ]
        if bad_line.startswith("D3_RELEASE_MANIFEST=1"):
            lines[0] = bad_line
        elif bad_line.startswith("image\t"):
            lines[1] = bad_line
        elif bad_line.startswith("probe\t"):
            lines[2] = bad_line
        else:
            lines.append(bad_line)
        bad_manifest = case_root / "bad.manifest"
        bad_manifest.write_text("\n".join(lines) + "\n")
        bad_env["RELEASE_MANIFEST"] = str(bad_manifest)
        res = run(bad_env)
        out = res.stdout + res.stderr
        assert res.returncode != 0, (bad_line, out)
        assert expected_err in out, (bad_line, out)
        assert not bad_log.exists() or "pull " not in bad_log.read_text()


def test_cross_version_rollback_between_3col_and_4col_manifests(tmp_path):
    # Part A: 4-col release fails and rolls back to legacy 3-col last_good_release (defaults 0644).
    root_a, env_a, log_a = _case_env(tmp_path, "part-a")
    deploy_a = Path(env_a["DEPLOY_DIR"])
    (deploy_a / "nginx").mkdir()
    live_conf = deploy_a / "nginx" / "nginx.conf"
    old_compose = COMPOSE_V1 + b"# legacy-3col\n"
    old_conf = b"legacy conf\n"
    state_dir = Path(env_a["STATE_DIR"])
    _write_ustar(state_dir / "files" / "abc123456789.tar", [
        ("docker-compose.yml", old_compose, 0o644),
        ("nginx/nginx.conf", old_conf, 0o644),
    ])
    (state_dir / "last_good_release").write_text("\n".join([
        "abc123456789",
        "D3_RELEASE_MANIFEST=1",
        "image\tfrontend\tfrontend",
        "image\tbackend\tbackend",
        "probe\thttp://localhost/frontend\t200",
        f"file\tdocker-compose.yml\t{hashlib.sha256(old_compose).hexdigest()}",
        f"file\tnginx/nginx.conf\t{hashlib.sha256(old_conf).hexdigest()}",
    ]) + "\n")
    m_new, t_new = _normalize_release_files(root_a, "def567890123", [
        ("docker-compose.yml", COMPOSE_V1 + b"# new-4col\n", 0o644),
        ("nginx/nginx.conf", b"new conf\n", 0o755),
    ])
    env_a.update(
        D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(m_new),
        RELEASE_FILES_TAR=str(t_new), HEALTHCHECK_RETRIES="1",
    )
    mock_file_install_docker(
        Path(env_a["DOCKER_BIN"]), log_a, str(live_conf.resolve()),
        compose_file=root_a / "compose-env.log",
    )
    mock_curl_sequence(Path(env_a["CURL_BIN"]), ["500", "200"])

    res_a = run(env_a)
    out_a = res_a.stdout + res_a.stderr
    assert res_a.returncode == 1, out_a
    assert "[release][config-rollback] sha=abc123456789 result=restored" in out_a
    assert live_conf.read_bytes() == old_conf
    assert stat.S_IMODE(live_conf.stat().st_mode) == 0o644
    assert (deploy_a / "docker-compose.yml").read_bytes() == old_compose
    assert stat.S_IMODE((deploy_a / "docker-compose.yml").stat().st_mode) == 0o644

    # Part B: 4-col previous_manifest guard parses 4th column cleanly and names only missing path.
    root_b, env_b, _, deploy_b, _ = _deploy_managed_v1(
        tmp_path,
        "part-b",
        [
            ("docker-compose.yml", COMPOSE_V1, 0o644),
            ("nginx/nginx.conf", b"v1 conf\n", 0o644),
        ],
        "nginx/nginx.conf",
    )
    (deploy_b / "bin").mkdir()
    m2, t2 = _normalize_release_files(root_b, "def567890123", [
        ("docker-compose.yml", COMPOSE_V1, 0o644),
        ("nginx/nginx.conf", b"v2 conf\n", 0o644),
        ("bin/extra.sh", b"#!/bin/sh\necho extra\n", 0o755),
    ])
    env_b.update(D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(m2), RELEASE_FILES_TAR=str(t2))
    mock_curl(Path(env_b["CURL_BIN"]), "500")
    res_b = run(env_b)
    out_b = res_b.stdout + res_b.stderr
    assert res_b.returncode == 4, out_b
    refusal = next(line for line in out_b.splitlines() if "rollback refused:" in line)
    assert "bin/extra.sh" in refusal
    assert "docker-compose.yml" not in refusal
    assert "nginx/nginx.conf" not in refusal


def test_host_rejects_subdirectory_compose_paths_in_manifest_and_tar(tmp_path):
    sha_hex = "a" * 64
    for idx, file_lines in enumerate([
        [f"file\tdeploy/docker-compose.yml\t{sha_hex}\t0644"],
        [f"file\ta/b/compose.yaml\t{sha_hex}"],
        [
            f"file\tdocker-compose.yml\t{sha_hex}\t0644",
            f"file\tdeploy/docker-compose.yml\t{'b' * 64}\t0644",
        ],
    ]):
        case_root, env, log = _case_env(tmp_path, f"sub-{idx}")
        manifest = case_root / "sub.manifest"
        manifest.write_text("\n".join([
            "D3_RELEASE_MANIFEST=1",
            "image\tfrontend\tfrontend",
            "probe\thttp://localhost/health\t200",
            *file_lines,
        ]) + "\n")
        env["RELEASE_MANIFEST"] = str(manifest)
        res = run(env)
        out = res.stdout + res.stderr
        assert res.returncode != 0, out
        assert "unsafe or forbidden file path in manifest" in out
        assert not log.exists() or "pull " not in log.read_text()

    check_script = '''source "$1"
! release_file_path_safe "deploy/docker-compose.yml"
! is_compose_file_path "deploy/docker-compose.yml"
release_file_path_safe "deploy/docker-compose.yml" 1
is_compose_file_path "deploy/docker-compose.yml" 1
! release_file_path_safe "deploy/.env" 1
release_file_path_safe "docker-compose.yml"
is_compose_file_path "docker-compose.yml"
release_file_path_safe "conf/nginx.conf"
! is_compose_file_path "conf/nginx.conf"
'''
    bash_res = subprocess.run(
        ["bash", "-ec", check_script, "bash", str(REPO_ROOT / "scripts" / "release_files.sh")],
        capture_output=True, text=True,
    )
    assert bash_res.returncode == 0, bash_res.stdout + bash_res.stderr


def test_legacy_nested_compose_rolls_back_while_new_release_still_rejected(tmp_path):
    root, env, log = _case_env(tmp_path, "legacy-nested-rb")
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "deploy").mkdir()
    (deploy / "nginx").mkdir()
    live_compose = deploy / "deploy" / "docker-compose.yml"
    live_conf = deploy / "nginx" / "nginx.conf"
    legacy_compose = COMPOSE_V1 + b"# legacy-nested\n"
    legacy_conf = b"legacy nested conf\n"
    state_dir = Path(env["STATE_DIR"])
    _write_ustar(state_dir / "files" / "abc123456789.tar", [
        ("deploy/docker-compose.yml", legacy_compose, 0o644),
        ("nginx/nginx.conf", legacy_conf, 0o644),
    ])
    (state_dir / "last_good_release").write_text("\n".join([
        "abc123456789",
        "D3_RELEASE_MANIFEST=1",
        "image\tfrontend\tfrontend",
        "image\tbackend\tbackend",
        "probe\thttp://localhost/frontend\t200",
        f"file\tdeploy/docker-compose.yml\t{hashlib.sha256(legacy_compose).hexdigest()}",
        f"file\tnginx/nginx.conf\t{hashlib.sha256(legacy_conf).hexdigest()}",
    ]) + "\n")
    cur_manifest = root / "def567890123.manifest"
    cur_manifest.write_text("\n".join([
        "D3_RELEASE_MANIFEST=1",
        "image\tfrontend\tfrontend",
        "image\tbackend\tbackend",
        "probe\thttp://localhost/frontend\t200",
    ]) + "\n")
    env.update(
        D3_RELEASE_TAG="def567890123",
        RELEASE_MANIFEST=str(cur_manifest),
        HEALTHCHECK_RETRIES="1",
    )
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=root / "compose-env.log",
    )
    mock_curl_sequence(Path(env["CURL_BIN"]), ["500", "200"])

    rb = run(env)
    rb_out = rb.stdout + rb.stderr
    assert rb.returncode == 1, rb_out
    assert "[release][config-rollback] sha=abc123456789 result=restored" in rb_out
    assert live_compose.read_bytes() == legacy_compose
    assert live_conf.read_bytes() == legacy_conf
    docker_lines = log.read_text().splitlines()
    assert any(" -f deploy/docker-compose.yml " in line and " up -d" in line for line in docker_lines)
    assert any("--force-recreate frontend" in line for line in docker_lines)

    # New release declaring deploy/docker-compose.yml must still be rejected.
    bad_root, bad_env, bad_log = _case_env(tmp_path, "new-nested-rejected")
    bad_manifest = bad_root / "bad.manifest"
    bad_manifest.write_text("\n".join([
        "D3_RELEASE_MANIFEST=1",
        "image\tfrontend\tfrontend",
        "probe\thttp://localhost/frontend\t200",
        f"file\tdeploy/docker-compose.yml\t{hashlib.sha256(legacy_compose).hexdigest()}\t0644",
    ]) + "\n")
    bad_env["RELEASE_MANIFEST"] = str(bad_manifest)
    rejected = run(bad_env)
    assert rejected.returncode != 0
    assert "unsafe or forbidden file path in manifest" in rejected.stdout + rejected.stderr
    assert not bad_log.exists() or "pull " not in bad_log.read_text()


def test_rc1_on_unmutated_missing_tar_does_not_set_rollback_unhealthy_while_mutated_returns_rc4(tmp_path):
    specs_v1 = [("docker-compose.yml", COMPOSE_V1, 0o644), ("nginx/nginx.conf", b"good v1\n", 0o644)]
    specs_v2 = [("docker-compose.yml", COMPOSE_V1, 0o644), ("nginx/nginx.conf", b"new v2\n", 0o644)]

    # Case 1: MUTATED == 0 (staging fails before live mutation) + missing previous tar -> rc=1.
    root1, env1, log1, deploy1, _ = _deploy_managed_v1(tmp_path, "unmutated", specs_v1, "nginx/nginx.conf")
    (Path(env1["STATE_DIR"]) / "files" / "abc123456789.tar").unlink()
    m2, t2 = _normalize_release_files(root1, "def567890123", specs_v2)
    t2.write_bytes(b"corrupt tar")
    env1.update(D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(m2), RELEASE_FILES_TAR=str(t2))
    log1.write_text("")

    res1 = run(env1)
    out1 = res1.stdout + res1.stderr
    assert res1.returncode == 1, out1
    assert "release file staging failed before live mutation" in out1
    assert "[release][config-rollback] sha=abc123456789 result=missing-tar" in out1
    assert (deploy1 / "nginx" / "nginx.conf").read_bytes() == b"good v1\n"
    assert not any("up -d" in line for line in log1.read_text().splitlines())
    wf_out1 = _classify_workflow_rc(tmp_path, res1.returncode)
    assert wf_out1.get("deploy_rc") == "1"
    assert "rollback_unhealthy" not in wf_out1

    # Case 2: MUTATED == 1 (live replaced + compose up ran, probe fails) + missing previous tar -> rc=4.
    root2, env2, log2, _, _ = _deploy_managed_v1(tmp_path, "mutated", specs_v1, "nginx/nginx.conf")
    (Path(env2["STATE_DIR"]) / "files" / "abc123456789.tar").unlink()
    m4, t4 = _normalize_release_files(root2, "def567890123", specs_v2)
    env2.update(D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(m4), RELEASE_FILES_TAR=str(t4))
    mock_curl(Path(env2["CURL_BIN"]), "500")
    log2.write_text("")

    res2 = run(env2)
    out2 = res2.stdout + res2.stderr
    assert res2.returncode == 4, out2
    assert "[release][config-rollback] sha=abc123456789 result=missing-tar" in out2
    assert any("up -d" in line for line in log2.read_text().splitlines())
    wf_out2 = _classify_workflow_rc(tmp_path, res2.returncode)
    assert wf_out2.get("deploy_rc") == "4"
    assert wf_out2.get("rollback_unhealthy") == "true"
