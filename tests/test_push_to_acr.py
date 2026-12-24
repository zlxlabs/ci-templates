"""Contract tests for the ACR image publisher's bounded retries."""

import hashlib
import os
import shlex
import subprocess
import time
from pathlib import Path

import pytest

from test_release_input import run_normalizer, valid_images


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "push_to_acr.sh"


def _env(tmp_path: Path, docker_bin: Path, **overrides: str) -> dict[str, str]:
    env = os.environ | {
        "ACR_REGISTRY": "registry.example",
        "ACR_NAMESPACE": "namespace",
        "IMAGE_NAME": "service",
        "GIT_SHA": "abc123",
        "DOCKER_BIN": str(docker_bin),
        "BUILD_CONTEXT": str(tmp_path),
        "DOCKERFILE": "Dockerfile",
        "PUSH_RETRY_DELAY_SECONDS": "0",
    }
    for name in ("UV_CONFIG_FILE", "PIP_INDEX_URL", "PIP_TRUSTED_HOST"):
        env.pop(name, None)
    env.update(overrides)
    return env


def _write_fake_docker(tmp_path: Path, body: str) -> Path:
    docker = tmp_path / "docker"
    argv_log = tmp_path / "docker-argv.log"
    docker.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "{ printf 'CALL'; printf ' %q' \"$@\"; printf '\\n'; } >> "
        f"\"{argv_log}\"\n"
        '''if [ "$1" = version ]; then
  [ ! -f "'''
        + str(tmp_path / "toolchain-unavailable")
        + '''" ] || exit 1
  echo "client=27.3 server=27.3"; exit 0
fi
if [ "$1" = info ]; then
  [ ! -f "'''
        + str(tmp_path / "toolchain-unavailable")
        + '''" ] || exit 1
  echo overlay2; exit 0
fi
if [ "$1" = buildx ] && [ "$2" = version ]; then
  [ ! -f "'''
        + str(tmp_path / "toolchain-unavailable")
        + '''" ] || exit 1
  echo "github.com/docker/buildx v0.19.0"; exit 0
fi
if [ "$1" = manifest ] && [ "$2" = inspect ]; then
  if [ -f "'''
        + str(tmp_path / "manifest-error")
        + '''" ]; then echo "unauthorized" >&2; exit 17; fi
  if [ -f "'''
        + str(tmp_path / "manifest-present")
        + '''" ]; then echo "manifest exists"; exit 0; fi
  echo "no such manifest: $3" >&2
  exit 1
fi
'''
        + body
    )
    docker.chmod(0o755)
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    return docker


def _all_recorded_argv(tmp_path: Path) -> list[list[str]]:
    return [shlex.split(line)[1:] for line in (tmp_path / "docker-argv.log").read_text().splitlines()]


def _recorded_argv(tmp_path: Path) -> list[list[str]]:
    metadata = {"version", "info"}
    return [
        call for call in _all_recorded_argv(tmp_path)
        if call[0] not in metadata and call[:2] != ["buildx", "version"]
        and call[:2] != ["manifest", "inspect"]
    ]


@pytest.mark.parametrize("fallback", [False, True])
def test_pypi_cache_args_and_identity(tmp_path, fallback):
    config = tmp_path / "uv config.toml"
    config.write_text("index config")
    args = tmp_path / "args"
    args.write_text("APP=value\n")
    docker = _write_fake_docker(tmp_path, 'if [ "$1" = buildx ] && [ "$2" = build ] && [ "' + str(int(fallback)) + '" = 1 ]; then exit 1; fi\nexit 0\n')
    env = _env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", BUILD_ARGS_FILE=str(args),
               UV_CONFIG_FILE=str(config), PIP_INDEX_URL="https://cache.example/simple", PIP_TRUSTED_HOST="cache.example")
    subprocess.run(["bash", str(SCRIPT)], env=env, check=True, capture_output=True)
    calls = _recorded_argv(tmp_path)
    buildx = next(c for c in calls if c[:2] == ["buildx", "build"])
    assert buildx[buildx.index("--secret") + 1] == f"id=uv_config,src={config}"
    builds = [buildx] + ([next(c for c in calls if c[0] == "build")] if fallback else [])
    for build in builds:
        assert "PIP_INDEX_URL=https://cache.example/simple" in build
        assert "PIP_TRUSTED_HOST=cache.example" in build
        assert f"io.zlxlabs.build_args_sha256={hashlib.sha256(args.read_bytes()).hexdigest()}" in build
    if fallback:
        assert "--secret" not in builds[1]


@pytest.mark.parametrize("fallback", [False, True])
def test_business_pypi_args_override_cache(tmp_path, fallback):
    args = tmp_path / "args"
    args.write_text("PIP_INDEX_URL=https://business.example/simple\nPIP_TRUSTED_HOST=business.example\n")
    docker = _write_fake_docker(tmp_path, 'if [ "$1" = buildx ] && [ "$2" = build ] && [ "' + str(int(fallback)) + '" = 1 ]; then exit 1; fi\nexit 0\n')
    env = _env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", BUILD_ARGS_FILE=str(args),
               PIP_INDEX_URL="https://cache.example/simple", PIP_TRUSTED_HOST="cache.example")
    subprocess.run(["bash", str(SCRIPT)], env=env, check=True, capture_output=True)
    builds = [c for c in _recorded_argv(tmp_path) if c[:2] == ["buildx", "build"] or c[0] == "build"]
    assert len(builds) == 1 + int(fallback)
    for build in builds:
        for name in ("PIP_INDEX_URL", "PIP_TRUSTED_HOST"):
            values = [build[i + 1] for i, arg in enumerate(build[:-1]) if arg == "--build-arg" and build[i + 1].startswith(name + "=")]
            assert len(values) == 2
            assert "cache.example" in values[0]
            assert "business.example" in values[1]


@pytest.mark.parametrize("character", [",", '\"', "\n"])
def test_pypi_secret_unsafe_path_is_skipped(tmp_path, character):
    config = tmp_path / f"uv{character}config.toml"
    config.write_text("index config")
    docker = _write_fake_docker(tmp_path, "exit 0\n")
    env = _env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", UV_CONFIG_FILE=str(config))
    subprocess.run(["bash", str(SCRIPT)], env=env, check=True, capture_output=True)
    build = next(c for c in _recorded_argv(tmp_path) if c[:2] == ["buildx", "build"])
    assert "--secret" not in build


@pytest.mark.parametrize("config", ["", "missing"])
def test_pypi_cache_absent(tmp_path, config):
    docker = _write_fake_docker(tmp_path, "exit 0\n")
    env = _env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", UV_CONFIG_FILE=str(tmp_path / config) if config else "")
    subprocess.run(["bash", str(SCRIPT)], env=env, check=True, capture_output=True)
    build = next(c for c in _recorded_argv(tmp_path) if c[:2] == ["buildx", "build"])
    assert "--secret" not in build
    assert not any(arg.startswith(("PIP_INDEX_URL=", "PIP_TRUSTED_HOST=")) for arg in build)


@pytest.mark.parametrize("args_file", [None, ""])
def test_existing_sha_is_pulled_without_build_or_acr_push(tmp_path, monkeypatch, args_file):
    monkeypatch.delenv("BUILD_ARGS_FILE", raising=False)
    if args_file is not None:
        monkeypatch.setenv("BUILD_ARGS_FILE", args_file)
    (tmp_path / "manifest-present").touch()
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = pull ] || [ "$1" = tag ] || [ "$1" = push ]; then exit 0; fi
if [ "$1" = build ] || ([ "$1" = buildx ] && [ "$2" = build ]); then exit 99; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", PUSH_MAX_ATTEMPTS="1"),
        text=True, capture_output=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "already exists → reuse" in result.stdout
    assert _all_recorded_argv(tmp_path) == [
        ["version", "--format", "client={{.Client.Version}} server={{.Server.Version}}"],
        ["buildx", "version"],
        ["info", "--format", "{{.Driver}}"],
        ["manifest", "inspect", "registry.example/namespace/service:abc123"],
        ["pull", "registry.example/namespace/service:abc123"],
        ["tag", "registry.example/namespace/service:abc123", "local.example:5001/namespace/service:abc123"],
        ["push", "local.example:5001/namespace/service:abc123"],
    ]
    assert not any(call[0] in {"build", "push"} and (call[0] == "build" or call[1].startswith("registry.example/"))
                   for call in _all_recorded_argv(tmp_path))


def test_missing_sha_builds_with_explicit_artifact_shape_then_pushes(tmp_path):
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ] || [ "$1" = push ]; then exit 0; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)], env=_env(tmp_path, docker, PUSH_MAX_ATTEMPTS="1"),
        text=True, capture_output=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _all_recorded_argv(tmp_path) == [
        ["version", "--format", "client={{.Client.Version}} server={{.Server.Version}}"],
        ["buildx", "version"],
        ["info", "--format", "{{.Driver}}"],
        ["manifest", "inspect", "registry.example/namespace/service:abc123"],
        ["build", "--provenance=false", "--sbom=false", "--build-arg", "GIT_SHA=abc123",
         "-f", f"{tmp_path}/Dockerfile", "-t", "registry.example/namespace/service:abc123", str(tmp_path)],
        ["push", "registry.example/namespace/service:abc123"],
    ]


@pytest.mark.parametrize("local_registry", ["", "local.example:5001"])
def test_normalized_build_args_reach_docker_as_literal_argv(tmp_path, local_registry):
    args_dir = tmp_path / "build args"
    images = valid_images()
    images[0]["build_args"] = {"LABEL": r"  $foo a;b\tail=x  ", "EMPTY": ""}
    normalized, _, _ = run_normalizer(tmp_path, images, build_args_dir=args_dir)
    assert normalized.returncode == 0, normalized.stderr
    args_file = args_dir / "frontend.args"
    assert args_file.read_bytes() == b"EMPTY=\nLABEL=  $foo a;b\\tail=x  \n"

    docker = _write_fake_docker(tmp_path, "exit 0\n")
    env = _env(tmp_path, docker, LOCAL_REGISTRY=local_registry, PUSH_MAX_ATTEMPTS="1")
    env.pop("BUILD_ARGS_FILE", None)
    command = ["buildx", "build"] if local_registry else ["build"]
    builds = []
    for override in ({}, {"BUILD_ARGS_FILE": ""}, {"BUILD_ARGS_FILE": str(args_file)}):
        (tmp_path / "docker-argv.log").write_text("")
        result = subprocess.run(["bash", str(SCRIPT)], env=env | override, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        build, = [call for call in _recorded_argv(tmp_path) if call[:len(command)] == command]
        builds.append(build)

    unset, empty, configured = builds
    assert empty == unset
    assert unset.count("--build-arg") == 1
    index = unset.index("GIT_SHA=abc123") + 1
    assert configured == unset[:index] + [
        "--build-arg", "EMPTY=", "--build-arg", r"LABEL=  $foo a;b\tail=x  ",
        "--label", f"io.zlxlabs.build_args_sha256={hashlib.sha256(args_file.read_bytes()).hexdigest()}",
    ] + unset[index:]


def test_sha_probe_error_fails_without_build_or_pull(tmp_path):
    (tmp_path / "manifest-error").touch()
    docker = _write_fake_docker(tmp_path, "exit 0\n")

    result = subprocess.run(
        ["bash", str(SCRIPT)], env=_env(tmp_path, docker), text=True, capture_output=True,
    )

    assert result.returncode != 0
    assert "::error::ACR-SHA-PROBE-FAILED" in result.stdout
    assert [call[:2] for call in _all_recorded_argv(tmp_path)] == [
        ["version", "--format"], ["buildx", "version"], ["info", "--format"], ["manifest", "inspect"],
    ]


def test_toolchain_fingerprint_is_logged_before_build(tmp_path):
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ] || [ "$1" = push ]; then exit 0; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)], env=_env(tmp_path, docker, PUSH_MAX_ATTEMPTS="1"),
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )

    assert result.returncode == 0, result.stdout
    fingerprint = "[push] toolchain: docker_client=27.3 docker_server=27.3 buildx=github.com/docker/buildx v0.19.0 storage_driver=overlay2"
    assert fingerprint in result.stdout
    assert result.stdout.index(fingerprint) < result.stdout.index("[push] building")
    calls = _all_recorded_argv(tmp_path)
    assert calls.index(["manifest", "inspect", "registry.example/namespace/service:abc123"]) < calls.index(
        ["build", "--provenance=false", "--sbom=false", "--build-arg", "GIT_SHA=abc123",
         "-f", f"{tmp_path}/Dockerfile", "-t", "registry.example/namespace/service:abc123", str(tmp_path)]
    )

    (tmp_path / "toolchain-unavailable").touch()
    unavailable = subprocess.run(
        ["bash", str(SCRIPT)], env=_env(tmp_path, docker, PUSH_MAX_ATTEMPTS="1"),
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    assert unavailable.returncode == 0, unavailable.stdout
    assert "[push] toolchain: docker_client=unknown docker_server=unknown buildx=unknown storage_driver=unknown" in unavailable.stdout
    assert [call[0] for call in _all_recorded_argv(tmp_path)[len(calls):]] == ["version", "buildx", "info", "manifest", "build", "push"]


def test_push_retries_a_transient_failure_without_rebuilding(tmp_path):
    calls = tmp_path / "calls"
    docker = _write_fake_docker(
        tmp_path,
        f'''if [ "$1" = build ]; then echo build >> "{calls}"; exit 0; fi
if [ "$1" = push ]; then
  echo "push:$2" >> "{calls}"
  [ "$(grep -c '^push:' "{calls}")" -eq 1 ] && exit 1
  exit 0
fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)], env=_env(tmp_path, docker, PUSH_MAX_ATTEMPTS="3"),
        text=True, capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == [
        "build",
        "push:registry.example/namespace/service:abc123",
        "push:registry.example/namespace/service:abc123",
    ]
    assert _recorded_argv(tmp_path) == [
        [
            "build",
            "--provenance=false",
            "--sbom=false",
            "--build-arg",
            "GIT_SHA=abc123",
            "-f",
            f"{tmp_path}/Dockerfile",
            "-t",
            "registry.example/namespace/service:abc123",
            str(tmp_path),
        ],
        ["push", "registry.example/namespace/service:abc123"],
        ["push", "registry.example/namespace/service:abc123"],
    ]
    assert all(call[0] != "buildx" for call in _recorded_argv(tmp_path))
    assert "attempt 2/3" in result.stdout


def test_push_times_out_and_stops_after_configured_attempts(tmp_path):
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ]; then exit 0; fi
if [ "$1" = push ]; then sleep 2; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, PUSH_TIMEOUT_SECONDS="1", PUSH_MAX_ATTEMPTS="2"),
        text=True, capture_output=True,
    )

    assert result.returncode != 0
    assert "timed out after 1s" in result.stdout
    assert "failed after 2 attempts" in result.stdout


def test_push_timeout_kills_a_client_that_ignores_sigterm(tmp_path):
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ]; then exit 0; fi
if [ "$1" = push ]; then trap '' TERM; sleep 10; fi
''',
    )

    started = time.monotonic()
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(
            tmp_path, docker, PUSH_TIMEOUT_SECONDS="1", PUSH_TIMEOUT_KILL_AFTER_SECONDS="1",
            PUSH_MAX_ATTEMPTS="1",
        ),
        text=True, capture_output=True,
    )

    assert result.returncode != 0
    assert time.monotonic() - started < 4
    assert "timed out after 1s" in result.stdout


def test_push_timeout_reaps_grandchildren_the_client_left_behind(tmp_path):
    """超时后整棵 docker 进程树都必须不再存活。这个场景比 sigterm 用例更苛刻：
    直接客户端不陷阱 TERM（一击即死），但它留下一个 trap 掉 TERM 的孙进程握住
    stdout 管道。GNU timeout 在这里同样泄漏（直接子进程一死它就收工，永远轮不
    到对整组补 KILL），uutils 连组 TERM 都不可靠——所以这条不变式只能由脚本自
    己持有：超时后先对整组 TERM，kill-after 内对整组补 KILL，客户端死后也要
    扫尾。孙进程的死活判定看 /proc/<pid> 消失或 stat 变 Z（SIGKILL 已送达后
    的收割是容器 init 的职责，不算泄漏）。红验基准：base（GNU 9.4）下孙进程
    存活约 30s 拽住管道，elapsed 断言必炸。"""
    pidfile = tmp_path / "grandchild.pid"
    docker = _write_fake_docker(
        tmp_path,
        'if [ "$1" = build ]; then exit 0; fi\n'
        'if [ "$1" = push ]; then\n'
        "  bash -c 'trap \"\" TERM; echo $$ > " + shlex.quote(str(pidfile)) + "; exec sleep 30' &\n"
        "  wait $!\n"
        "fi\n",
    )

    started = time.monotonic()
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(
            tmp_path, docker, PUSH_TIMEOUT_SECONDS="1", PUSH_TIMEOUT_KILL_AFTER_SECONDS="1",
            PUSH_MAX_ATTEMPTS="1",
        ),
        text=True, capture_output=True,
    )
    elapsed = time.monotonic() - started

    assert result.returncode != 0
    assert elapsed < 4, f"push attempt took {elapsed:.1f}s — a grandchild is holding the log pipe"
    assert "timed out after 1s" in result.stdout

    assert pidfile.exists(), "fake docker must record its grandchild pid"
    grandchild = int(pidfile.read_text().strip())
    stat = Path(f"/proc/{grandchild}/stat")
    deadline = time.monotonic() + 3
    state = None
    while time.monotonic() < deadline:
        if not stat.exists():
            state = "gone"
            break
        # stat 形如 "pid (comm) state ..."：comm 可能带空格/括号，按最后一个
        # 右括号切，切出来的第一个字段才是 state。
        state = stat.read_text().rsplit(")", 1)[-1].split()[0]
        if state == "Z":
            break
        time.sleep(0.15)
    assert state in {"gone", "Z"}, f"grandchild pid {grandchild} still alive (state={state}) after timeout"


def test_push_bounds_cannot_be_relaxed(tmp_path):
    docker = _write_fake_docker(tmp_path, 'exit 0\n')

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, PUSH_TIMEOUT_SECONDS="301", PUSH_MAX_ATTEMPTS="4"),
        text=True, capture_output=True,
    )

    assert result.returncode == 2
    assert "PUSH_TIMEOUT_SECONDS must not exceed 300" in result.stderr


# --- local registry dual-push (opt-in; LOCAL_REGISTRY empty = ACR-only) ---
# 本地 registry 是部署关键路径,ACR 是异地存档 + 拉取回退。下面的既有测试不设置
# LOCAL_REGISTRY,验证默认情况下不会出现本地 tag/push 调用。

def test_local_registry_pushes_both_targets_when_set(tmp_path):
    """LOCAL_REGISTRY 设置后:build 一次,retag 到本地路径,先推本地再推 ACR,两处都要推。"""
    calls = tmp_path / "calls"
    docker = _write_fake_docker(
        tmp_path,
        f'''if [ "$1" = build ]; then echo build >> "{calls}"; exit 0; fi
if [ "$1" = tag ]; then echo "tag $2 $3" >> "{calls}"; exit 0; fi
if [ "$1" = push ]; then echo "push $2" >> "{calls}"; exit 0; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001"),
        text=True, capture_output=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.read_text().splitlines() == [
        "tag registry.example/namespace/service:abc123 local.example:5001/namespace/service:abc123",
        "push local.example:5001/namespace/service:abc123",
        "push registry.example/namespace/service:abc123",
    ]
    recorded = _recorded_argv(tmp_path)
    assert recorded[0] == ["buildx", "inspect", "ci-templates-registry-cache"]
    assert recorded[1] == [
        "buildx",
        "build",
        "--builder",
        "ci-templates-registry-cache",
        "--provenance=false",
        "--sbom=false",
        "--build-arg",
        "GIT_SHA=abc123",
        "-f",
        f"{tmp_path}/Dockerfile",
        "-t",
        "registry.example/namespace/service:abc123",
        "--cache-from",
        "type=registry,ref=local.example:5001/namespace/service:buildcache",
        "--cache-to",
        "type=registry,ref=local.example:5001/namespace/service:buildcache,mode=max,ignore-error=true",
        "--load",
        str(tmp_path),
    ]
    assert all(call[:2] != ["buildx", "create"] for call in recorded)
    # --load 有专属守卫,而不只是上面那张大 argv 表里的一个元素:docker-container
    # driver 的产物默认**不进**本地 daemon,少了它下面的 tag/push 会推一个陈旧或
    # 不存在的镜像——静默出错,是本增量最危险的失败模式。断言独立一条,回归时的
    # 报错才说得清是哪个不变式挂了,而不是一屏 argv 的 diff。
    assert "--load" in recorded[1], (
        "buildx build must --load into the local daemon, otherwise the tag/push below "
        "would operate on a stale or missing image"
    )
    assert recorded[2:] == [
        [
            "tag",
            "registry.example/namespace/service:abc123",
            "local.example:5001/namespace/service:abc123",
        ],
        ["push", "local.example:5001/namespace/service:abc123"],
        ["push", "registry.example/namespace/service:abc123"],
    ]


def test_builder_create_failure_falls_back_to_classic_build(tmp_path):
    calls = tmp_path / "calls"
    docker = _write_fake_docker(
        tmp_path,
        f'''if [ "$1" = buildx ] && [ "$2" = inspect ]; then exit 1; fi
if [ "$1" = buildx ] && [ "$2" = create ]; then exit 1; fi
if [ "$1" = build ]; then echo build >> "{calls}"; exit 0; fi
if [ "$1" = tag ] || [ "$1" = push ]; then exit 0; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", PUSH_MAX_ATTEMPTS="1"),
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::buildx builder initialization failed; falling back to classic docker build" in result.stdout
    assert _recorded_argv(tmp_path) == [
        ["buildx", "inspect", "ci-templates-registry-cache"],
        [
            "buildx",
            "create",
            "--name",
            "ci-templates-registry-cache",
            "--driver",
            "docker-container",
            "--bootstrap",
        ],
        [
            "build",
            "--provenance=false",
            "--sbom=false",
            "--build-arg",
            "GIT_SHA=abc123",
            "-f",
            f"{tmp_path}/Dockerfile",
            "-t",
            "registry.example/namespace/service:abc123",
            str(tmp_path),
        ],
        [
            "tag",
            "registry.example/namespace/service:abc123",
            "local.example:5001/namespace/service:abc123",
        ],
        ["push", "local.example:5001/namespace/service:abc123"],
        ["push", "registry.example/namespace/service:abc123"],
    ]


def test_buildx_failure_falls_back_to_classic_build(tmp_path):
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = buildx ] && [ "$2" = inspect ]; then exit 0; fi
if [ "$1" = buildx ] && [ "$2" = build ]; then exit 1; fi
if [ "$1" = build ]; then exit 0; fi
if [ "$1" = tag ] || [ "$1" = push ]; then exit 0; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", PUSH_MAX_ATTEMPTS="1"),
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::buildx build failed; falling back to classic docker build" in result.stdout
    assert _recorded_argv(tmp_path) == [
        ["buildx", "inspect", "ci-templates-registry-cache"],
        [
            "buildx",
            "build",
            "--builder",
            "ci-templates-registry-cache",
            "--provenance=false",
            "--sbom=false",
            "--build-arg",
            "GIT_SHA=abc123",
            "-f",
            f"{tmp_path}/Dockerfile",
            "-t",
            "registry.example/namespace/service:abc123",
            "--cache-from",
            "type=registry,ref=local.example:5001/namespace/service:buildcache",
            "--cache-to",
            "type=registry,ref=local.example:5001/namespace/service:buildcache,mode=max,ignore-error=true",
            "--load",
            str(tmp_path),
        ],
        [
            "build",
            "--provenance=false",
            "--sbom=false",
            "--build-arg",
            "GIT_SHA=abc123",
            "-f",
            f"{tmp_path}/Dockerfile",
            "-t",
            "registry.example/namespace/service:abc123",
            str(tmp_path),
        ],
        [
            "tag",
            "registry.example/namespace/service:abc123",
            "local.example:5001/namespace/service:abc123",
        ],
        ["push", "local.example:5001/namespace/service:abc123"],
        ["push", "registry.example/namespace/service:abc123"],
    ]


def test_fallback_classic_build_failure_is_propagated(tmp_path):
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = buildx ] && [ "$2" = inspect ]; then exit 0; fi
if [ "$1" = buildx ] && [ "$2" = build ]; then exit 1; fi
if [ "$1" = build ]; then exit 17; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", PUSH_MAX_ATTEMPTS="1"),
        text=True,
        capture_output=True,
    )

    assert result.returncode == 17
    recorded = _recorded_argv(tmp_path)
    # 恰好三次调用:inspect → buildx build(失败) → classic build(失败)。锁死调用
    # 次数而不只是最后一条,否则「降级路径里多跑了一次 buildx build 才放弃」这类
    # 回归不会被发现——降级必须只发生一次。
    assert len(recorded) == 3, f"fallback must happen exactly once, got: {recorded}"
    assert recorded[0] == ["buildx", "inspect", "ci-templates-registry-cache"]
    assert recorded[1][:2] == ["buildx", "build"]
    assert recorded[-1] == [
        "build",
        "--provenance=false",
        "--sbom=false",
        "--build-arg",
        "GIT_SHA=abc123",
        "-f",
        f"{tmp_path}/Dockerfile",
        "-t",
        "registry.example/namespace/service:abc123",
        str(tmp_path),
    ]
    assert all(call[0] not in {"tag", "push"} for call in recorded)


def test_local_registry_push_failure_falls_back_to_acr_only(tmp_path):
    """本地 push 失败、ACR 成功 → 非致命:告警 + 退出 0,这次部署退化为纯 ACR。"""
    calls = tmp_path / "calls"
    docker = _write_fake_docker(
        tmp_path,
        f'''echo "$@" >> "{calls}"
if [ "$1" = build ] || [ "$1" = tag ]; then exit 0; fi
if [ "$1" = push ]; then
  case "$2" in
    local.example:5001/*) exit 1 ;;
    *) exit 0 ;;
  esac
fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", PUSH_MAX_ATTEMPTS="1"),
        text=True, capture_output=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "local registry push failed" in result.stdout
    assert "push registry.example/namespace/service:abc123" in calls.read_text()


def test_acr_push_failure_with_local_registry_ok_is_fatal(tmp_path):
    """本地 push 成功也不能掩盖 ACR push 失败：ACR 归档失败必须致命。"""
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ] || [ "$1" = tag ]; then exit 0; fi
if [ "$1" = push ]; then
  case "$2" in
    registry.example/*) exit 1 ;;
    *) exit 0 ;;
  esac
fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", PUSH_MAX_ATTEMPTS="1"),
        text=True, capture_output=True,
    )

    assert result.returncode != 0
    assert "::error::push failed for abc123 to every configured registry — image not available anywhere" in result.stdout


def test_local_registry_and_acr_both_failing_is_fatal(tmp_path):
    """两处都失败 → 镜像不在任何地方,必须致命退出,不能悄悄放行一个哪都拉不到的 SHA。"""
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ] || [ "$1" = tag ]; then exit 0; fi
if [ "$1" = push ]; then exit 1; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", PUSH_MAX_ATTEMPTS="1"),
        text=True, capture_output=True,
    )

    assert result.returncode != 0
    assert "image not available anywhere" in result.stdout


def test_local_registry_rejects_credentials_in_host(tmp_path):
    """user:pass@host 形式必须被拒绝——否则凭据会随镜像引用流进 tag/push 命令行和日志
    (OCR round-1 finding #5/#13,P1 不变式:凭据不得泄漏)。"""
    docker = _write_fake_docker(tmp_path, "exit 0\n")
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="user:secretpw@local.example:5001"),
        text=True, capture_output=True,
    )
    assert result.returncode == 2
    assert "invalid shape" in result.stderr
    # 校验本身绝不能回显原值,否则错误信息自己就是一条泄漏点。
    assert "secretpw" not in result.stdout
    assert "secretpw" not in result.stderr


def test_local_registry_rejects_scheme_prefix(tmp_path):
    docker = _write_fake_docker(tmp_path, "exit 0\n")
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="https://local.example:5001"),
        text=True, capture_output=True,
    )
    assert result.returncode == 2
    assert "invalid shape" in result.stderr


def test_local_registry_rejects_embedded_path(tmp_path):
    docker = _write_fake_docker(tmp_path, "exit 0\n")
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001/extra"),
        text=True, capture_output=True,
    )
    assert result.returncode == 2
    assert "invalid shape" in result.stderr


def test_local_registry_rejects_leading_dash_flag_injection(tmp_path):
    """"--evil-flag" 形式(不含 @、不含 /、不含协议前缀)必须被拒绝——它能通过一个
    不锚定首字符的正则,拼进 docker tag/push 的镜像引用后会被 docker CLI 当成
    命令行 flag 解析,而不是镜像名(OCR round-2 finding #4/#7,high)。"""
    docker = _write_fake_docker(tmp_path, "exit 0\n")
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="--evil-flag"),
        text=True, capture_output=True,
    )
    assert result.returncode == 2
    assert "invalid shape" in result.stderr


def test_local_registry_accepts_plain_host_port(tmp_path):
    """回归护栏:合法的 host:port(含端口)不应该被新校验误伤。"""
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ] || [ "$1" = tag ]; then exit 0; fi
if [ "$1" = push ]; then exit 0; fi
''',
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001"),
        text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_default_path_success_stdout_is_exact_no_extra_lines(tmp_path):
    """默认路径成功时保留既定收尾 summary,不额外打印本地 registry 汇总行；工具链指纹
    是单独的诊断输出,此处只锁定结尾行(OCR round-3 finding #4/#9)。"""
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ]; then exit 0; fi
if [ "$1" = push ]; then exit 0; fi
''',
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)], env=_env(tmp_path, docker), text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith(
        "[push] done: registry.example/namespace/service:abc123"
    ), result.stdout
    assert "image not available anywhere" not in result.stdout


def test_default_path_stdout_never_mentions_local_registry(tmp_path):
    """LOCAL_REGISTRY 未设置(默认)→ 输出里不出现 "local" 字样,防止后来者加一行
    诊断 log 就悄悄破坏了默认路径与下游 grep 的假设(OCR round-1 finding #8/#9)。"""
    docker = _write_fake_docker(
        tmp_path,
        '''if [ "$1" = build ]; then exit 0; fi
if [ "$1" = push ]; then exit 0; fi
''',
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)], env=_env(tmp_path, docker), text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "local" not in result.stdout.lower()
    assert "local" not in result.stderr.lower()


def test_local_retag_failure_skips_local_push_and_falls_back_to_acr(tmp_path):
    """build 后的本地 retag 本身失败(极端情况,如磁盘满)→ 不尝试本地 push,直接走 ACR。"""
    calls = tmp_path / "calls"
    docker = _write_fake_docker(
        tmp_path,
        f'''if [ "$1" = build ]; then echo build >> "{calls}"; exit 0; fi
if [ "$1" = tag ]; then echo "tag $2 $3" >> "{calls}"; exit 1; fi
if [ "$1" = push ]; then echo "push $2" >> "{calls}"; exit 0; fi
''',
    )

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_env(tmp_path, docker, LOCAL_REGISTRY="local.example:5001", PUSH_MAX_ATTEMPTS="1"),
        text=True, capture_output=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "local retag" in result.stdout
    assert calls.read_text().splitlines() == [
        "tag registry.example/namespace/service:abc123 local.example:5001/namespace/service:abc123",
        "push registry.example/namespace/service:abc123",
    ]
