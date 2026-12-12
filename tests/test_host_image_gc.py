"""Host-locked Docker image GC (ci-templates #132).

Drives the real scripts/host-gc/docker-image-gc.sh with a docker stand-in and
a df stand-in. Asserts the stand-in's argv log: what was removed, what was
never called, and the grep-able skip / alert / timeout / config lines.
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GC_SH = REPO_ROOT / "scripts" / "host-gc" / "docker-image-gc.sh"
SYSTEMD_DIR = REPO_ROOT / "scripts" / "host-gc" / "systemd"
README = REPO_ROOT / "scripts" / "host-gc" / "README.md"

NOW = 1_700_000_000
HOUR = 3600
RETENTION_HOURS = 72

# sha256-shaped ids so the script's per-id rm is visible in the log.
IMG_FRESH = "sha256:aaa111"  # Created 10d ago, LastTagTime 1h ago, unreferenced
IMG_STALE = "sha256:bbb222"  # LastTagTime 100h ago, unreferenced -> removed
IMG_USED = "sha256:ccc333"  # LastTagTime 100h ago, referenced by exited container
IMG_MISSING = "sha256:ddd444"  # LastTagTime zero value, unreferenced -> kept


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _iso(epoch: int) -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%S.474661011Z", time.gmtime(epoch))


def _images() -> dict[str, str]:
    return {
        IMG_FRESH: _iso(NOW - 1 * HOUR),
        IMG_STALE: _iso(NOW - 100 * HOUR),
        IMG_USED: _iso(NOW - 100 * HOUR),
        IMG_MISSING: "0001-01-01T00:00:00Z",
    }


# (container id, image id the container is actually bound to). Two containers
# share IMG_USED so the script must pass every cid to one container inspect.
DEFAULT_CONTAINERS = [("c-used-a", IMG_USED), ("c-used-b", IMG_USED)]


def _install_standins(
    tmp_path: Path,
    *,
    df_pcts: list[int],
    hang: bool = False,
    containers: list[tuple[str, str]] | None = None,
    images: dict[str, str] | None = None,
) -> dict[str, Path]:
    log = tmp_path / "docker.argv"
    log.write_text("")
    id_format = "{{.Id}}"
    df_state = tmp_path / "df.seq"
    df_state.write_text("\n".join(str(p) for p in df_pcts) + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if containers is None:
        containers = list(DEFAULT_CONTAINERS)

    if images is None:
        images = _images()
    inspect_cases = "\n".join(
        f"  {image_id}) printf '%s\\n' '{last_tag}' ;;"
        for image_id, last_tag in images.items()
    )
    id_lines = "\n".join(f"printf '%s\\n' '{image_id}'" for image_id in images)
    cid_lines = "\n".join(
        f"    printf '%s\\n' '{cid}'" for cid, _image_id in containers
    )
    bound_cases = "\n".join(
        f"      {cid}) printf '%s\\n' '{image_id}' ;;"
        for cid, image_id in containers
    )
    hang_line = "sleep 30" if hang else "true"
    docker_body = "\n".join([
        "#!/bin/bash",
        f"printf '%s\\n' \"$*\" >> '{log}'",
        hang_line,
        'case "$1 $2" in',
        '  "ps -aq")',
        "    # Extra args are the old '{{.Image}}' format path. That prints the",
        "    # creation tag, which now points at a different image.",
        '    if [ "$#" -ne 2 ]; then printf \'%s\\n\' \'demo:moved\'; exit 0; fi',
        cid_lines,
        "    ;;",
        '  "container inspect")',
        "    shift 4",
        '    for cid in "$@"; do',
        '      case "$cid" in',
        bound_cases,
        "        *) printf 'unexpected-cid %s\\n' \"$cid\" >&2; exit 97 ;;",
        "      esac",
        "    done",
        "    ;;",
        '  "image inspect")',
        "    # Resolving the moved tag yields the tag's current id, not the",
        "    # container's bound id. A correct GC never takes this branch.",
        "    if [ \"$5\" = 'demo:moved' ]; then printf '%s\\n' 'sha256:not-bound'; exit 0; fi",
        f"    if [ \"$4\" = '{id_format}' ]; then printf '%s\\n' \"$5\"; exit 0; fi",
        '    case "$5" in',
        inspect_cases,
        "      *) printf 'unexpected-inspect %s\\n' \"$5\" >&2; exit 97 ;;",
        "    esac",
        "    ;;",
        '  "image ls")',
        id_lines,
        "    ;;",
        '  "image rm"|"image prune"|"builder prune"|"info --format")',
        "    exit 0",
        "    ;;",
        "  *)",
        "    printf 'unexpected-docker %s\\n' \"$*\" >&2",
        "    exit 97",
        "    ;;",
        "esac",
        "",
    ])
    _write_exec(bin_dir / "docker", docker_body)

    df_body = "\n".join([
        "#!/bin/bash",
        f"state='{df_state}'",
        'pct=$(head -n 1 "$state")',
        'tail -n +2 "$state" > "$state.next"',
        'mv "$state.next" "$state"',
        "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n'",
        "printf 'standin 100 50 50 %s%% /\\n' \"$pct\"",
        "",
    ])
    _write_exec(bin_dir / "df", df_body)
    return {"log": log, "bin": bin_dir, "df_state": df_state}


def _run(tmp_path: Path, standins: dict[str, Path], extra: dict | None = None, timeout: int = 20):
    env = dict(os.environ)
    env.update(
        PATH=f"{standins['bin']}:{env.get('PATH', '')}",
        DOCKER_BIN=str(standins["bin"] / "docker"),
        HOST_LOCK=str(tmp_path / "fleet-deploy.lock"),
        GC_LOCK_WAIT_SECONDS="2",
        GC_HOLD_TIMEOUT_SECONDS="30",
        GC_RETENTION_HOURS=str(RETENTION_HOURS),
        GC_EMERGENCY_DISK_PCT="85",
        GC_ALERT_DISK_PCT="85",
        GC_DISK_PATH="/",
        GC_NOW_EPOCH=str(NOW),
        GC_DISK_USED_PCT_OVERRIDE="",
    )
    if extra:
        env.update(extra)
    return subprocess.run(
        ["bash", str(GC_SH)],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _argv(standins: dict[str, Path]) -> list[str]:
    text = standins["log"].read_text()
    return [line for line in text.splitlines() if line]


def test_go_and_rfc3339_last_tag_times(tmp_path: Path):
    images = {
        "sha256:one": "2026-12-06 13:28:24.618356 +0000 UTC",
        "sha256:two": "2026-12-06 13:28:24.618356+0000 UTC",
        "sha256:three": "2026-12-06 13:28:24.618356123 +0800 CST m=+0.123",
        "sha256:four": "2026-12-06T14:55:28.533956539Z",
        "sha256:five": "2026-12-06T13:28:24+08:00",
        "sha256:six": "2026-12-06 13:28:24 -0500 EST",
    }
    standins = _install_standins(tmp_path, df_pcts=[10, 10], containers=[], images=images)
    # Cutoff separates the UTC and +0800 representations of the same wall time.
    result = _run(tmp_path, standins, {"GC_NOW_EPOCH": "1796810400"})
    assert result.returncode == 0, result.stderr
    calls = _argv(standins)
    assert "image rm -f sha256:three" in calls
    assert "image rm -f sha256:five" in calls
    assert "image rm -f sha256:one" not in calls
    assert "image rm -f sha256:two" not in calls
    assert "image rm -f sha256:four" not in calls
    assert "image rm -f sha256:six" not in calls


def test_skips_cleanly_when_host_lock_is_held(tmp_path: Path):
    standins = _install_standins(tmp_path, df_pcts=[10])
    lock = tmp_path / "fleet-deploy.lock"
    lock.write_text("")
    holder = subprocess.Popen(
        ["flock", "-x", str(lock), "sleep", "30"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        res = _run(tmp_path, standins, {"GC_LOCK_WAIT_SECONDS": "1"})
    finally:
        holder.terminate()
        holder.wait(timeout=5)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "host-image-gc-skipped-lock-busy" in res.stdout
    assert _argv(standins) == []


def test_normal_tier_removes_only_stale_unreferenced_by_last_tag_time(tmp_path: Path):
    standins = _install_standins(tmp_path, df_pcts=[40, 40])
    res = _run(tmp_path, standins)
    assert res.returncode == 0, res.stdout + res.stderr
    argv = _argv(standins)
    removed = [line for line in argv if line.startswith("image rm")]
    assert removed == [f"image rm -f {IMG_STALE}"]
    # Bound image id comes from container inspect, not from ps .Image.
    assert "ps -aq" in argv
    assert not any(line.startswith("ps ") and line != "ps -aq" for line in argv)
    assert "container inspect --format {{.Image}} c-used-a c-used-b" in argv
    assert not any("demo:moved" in line for line in argv)
    assert not any(line.startswith("image inspect") and "{{.Id}}" in line for line in argv)
    assert "image prune -af" not in argv
    assert "builder prune -f" in argv
    assert not any("until=" in line for line in argv)
    assert "reason=last-tag-fresh" in res.stdout
    assert "reason=container-ref" in res.stdout
    assert "reason=last-tag-missing" in res.stdout
    assert f"remove id={IMG_STALE}" in res.stdout


def test_no_containers_skips_container_inspect(tmp_path: Path):
    standins = _install_standins(tmp_path, df_pcts=[40, 40], containers=[])
    res = _run(tmp_path, standins)
    assert res.returncode == 0, res.stdout + res.stderr
    argv = _argv(standins)
    assert "ps -aq" in argv
    assert not any(line.startswith("container inspect") for line in argv)
    removed = [line for line in argv if line.startswith("image rm")]
    assert removed == [f"image rm -f {IMG_STALE}", f"image rm -f {IMG_USED}"]


def test_zero_disk_percent_stays_in_normal_tier(tmp_path: Path):
    standins = _install_standins(tmp_path, df_pcts=[0, 0])
    res = _run(tmp_path, standins)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "host-image-gc-invalid-config" not in res.stdout + res.stderr
    assert "disk-used-pct=0" in res.stdout
    assert "tier=normal" in res.stdout
    assert f"image rm -f {IMG_STALE}" in _argv(standins)


def test_emergency_tier_prunes_while_holding_lock_then_exits_zero(tmp_path: Path):
    # Pre-clean override forces the emergency tier; post-clean df reads 40.
    standins = _install_standins(tmp_path, df_pcts=[40])
    res = _run(tmp_path, standins, {"GC_DISK_USED_PCT_OVERRIDE": "90"})
    assert res.returncode == 0, res.stdout + res.stderr
    argv = _argv(standins)
    assert "image prune -af" in argv
    assert "builder prune -f" in argv
    assert "tier=emergency" in res.stdout
    assert "host-image-gc-disk-still-high" not in res.stdout
    assert "host-image-gc-skipped-lock-busy" not in res.stdout


def test_emergency_tier_fails_loud_when_disk_stays_high(tmp_path: Path):
    standins = _install_standins(tmp_path, df_pcts=[90])
    res = _run(tmp_path, standins, {"GC_DISK_USED_PCT_OVERRIDE": "90"})
    assert res.returncode != 0, res.stdout + res.stderr
    assert "image prune -af" in _argv(standins)
    assert "host-image-gc-disk-still-high" in res.stdout
    assert "tier=emergency" in res.stdout


def test_hold_timeout_kills_stuck_docker_and_releases_lock(tmp_path: Path):
    standins = _install_standins(tmp_path, df_pcts=[40, 40], hang=True)
    res = _run(
        tmp_path,
        standins,
        {"GC_HOLD_TIMEOUT_SECONDS": "1", "GC_DISK_USED_PCT_OVERRIDE": "90"},
        timeout=20,
    )
    assert res.returncode != 0, res.stdout + res.stderr
    assert "host-image-gc-timeout" in res.stdout
    # Lock must be free again: a second flock acquires immediately.
    lock = tmp_path / "fleet-deploy.lock"
    probe = subprocess.run(
        ["flock", "-w", "2", "-E", "75", "-x", str(lock), "true"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert probe.returncode == 0, probe.stderr


def test_invalid_config_fails_before_any_docker_call(tmp_path: Path):
    standins = _install_standins(tmp_path, df_pcts=[40])
    res = _run(tmp_path, standins, {"GC_RETENTION_HOURS": "0"})
    assert res.returncode != 0
    assert "host-image-gc-invalid-config" in res.stdout
    assert _argv(standins) == []

    res = _run(tmp_path, standins, {"GC_EMERGENCY_DISK_PCT": "101"})
    assert res.returncode != 0
    assert "host-image-gc-invalid-config" in res.stdout
    assert _argv(standins) == []

    res = _run(tmp_path, standins, {"GC_LOCK_WAIT_SECONDS": "-1"})
    assert res.returncode != 0
    assert "host-image-gc-invalid-config" in res.stdout

    res = _run(tmp_path, standins, {"GC_EMERGENCY_DISK_PCT": "0"})
    assert res.returncode != 0
    assert "host-image-gc-invalid-config" in res.stdout
    assert _argv(standins) == []

    res = _run(tmp_path, standins, {"GC_ALERT_DISK_PCT": "0"})
    assert res.returncode != 0
    assert "host-image-gc-invalid-config" in res.stdout
    assert _argv(standins) == []


def test_systemd_unit_is_oneshot_timer_without_until_filter():
    service = (SYSTEMD_DIR / "d3-docker-image-gc.service").read_text()
    timer = (SYSTEMD_DIR / "d3-docker-image-gc.timer").read_text()
    script = GC_SH.read_text()
    readme = README.read_text()
    assert "Type=oneshot" in service
    assert "User=__DEPLOY_USER__" in service
    assert "ExecStart=__GC_SH__" in service
    assert "OnBootSec=15min" in timer
    assert "OnUnitActiveSec=6h" in timer
    assert "RandomizedDelaySec=10min" in timer
    assert "Persistent=true" in timer
    assert "until=" not in service
    assert "until=" not in timer
    assert "until=" not in script
    assert "--filter until" not in script
    assert ".deploy-state" in script
    assert "host-image-gc-disk-still-high" in script
    assert "fleet-deploy.lock" in readme
    assert "docker-prune.sh" in readme
    assert "__DEPLOY_USER__" in readme
    assert "__GC_SH__" in readme


def test_readme_documents_systemd_journal_failure_visibility_without_monitoring_claim():
    readme = README.read_text()
    assert "监控" not in readme
    assert "systemctl --failed" in readme
    assert "systemctl status d3-docker-image-gc.service" in readme
    assert "journalctl -u d3-docker-image-gc.service" in readme
