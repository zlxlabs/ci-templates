#!/bin/bash
# Host-side Docker image GC (ci-templates #132, host-locked-docker-image-gc).
#
# Mutually exclusive with deploys via /var/lock/fleet-deploy.lock. A busy lock
# is a clean skip (exit 0): GC must never block a deploy. The held window is
# bounded by `timeout` so a stuck docker cannot stretch BUSY_LOCK_TIMEOUT.
#
# Retention uses Metadata.LastTagTime, never Created: a re-tagged old SHA must
# stay. Images referenced by any container (running or exited) are kept.
# Missing LastTagTime is kept in the normal tier and only removed by the
# emergency unreferenced prune. This script never reads or deletes
# .deploy-state/** and never talks to a registry.
set -euo pipefail

DOCKER_BIN="${DOCKER_BIN:-docker}"
HOST_LOCK="${HOST_LOCK:-/var/lock/fleet-deploy.lock}"
GC_LOCK_WAIT_SECONDS="${GC_LOCK_WAIT_SECONDS:-10}"
GC_HOLD_TIMEOUT_SECONDS="${GC_HOLD_TIMEOUT_SECONDS:-120}"
GC_RETENTION_HOURS="${GC_RETENTION_HOURS:-72}"
GC_EMERGENCY_DISK_PCT="${GC_EMERGENCY_DISK_PCT:-85}"
GC_ALERT_DISK_PCT="${GC_ALERT_DISK_PCT:-85}"
GC_DISK_PATH="${GC_DISK_PATH:-}"
GC_NOW_EPOCH="${GC_NOW_EPOCH:-}"
GC_DISK_USED_PCT_OVERRIDE="${GC_DISK_USED_PCT_OVERRIDE:-}"

gc_log() {
  printf 'host-image-gc %s\n' "$*"
}

fail_config() {
  gc_log "host-image-gc-invalid-config $1"
  exit 1
}

is_positive_integer() {
  [[ "$1" =~ ^[1-9][0-9]*$ ]]
}

is_non_negative_integer() {
  [[ "$1" =~ ^[0-9]+$ ]]
}

# Config thresholds reject 0: a 0% emergency line would never arm. A live df
# reading may legitimately be 0 on an empty mount, so disk samples use
# is_disk_percent instead.
is_percent() {
  [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 100 ]
}

is_disk_percent() {
  [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 0 ] && [ "$1" -le 100 ]
}

validate_config() {
  is_positive_integer "$GC_LOCK_WAIT_SECONDS" \
    || fail_config "GC_LOCK_WAIT_SECONDS=${GC_LOCK_WAIT_SECONDS}"
  is_positive_integer "$GC_HOLD_TIMEOUT_SECONDS" \
    || fail_config "GC_HOLD_TIMEOUT_SECONDS=${GC_HOLD_TIMEOUT_SECONDS}"
  is_positive_integer "$GC_RETENTION_HOURS" \
    || fail_config "GC_RETENTION_HOURS=${GC_RETENTION_HOURS}"
  is_percent "$GC_EMERGENCY_DISK_PCT" \
    || fail_config "GC_EMERGENCY_DISK_PCT=${GC_EMERGENCY_DISK_PCT}"
  is_percent "$GC_ALERT_DISK_PCT" \
    || fail_config "GC_ALERT_DISK_PCT=${GC_ALERT_DISK_PCT}"
  if [ -n "$GC_NOW_EPOCH" ] && ! is_non_negative_integer "$GC_NOW_EPOCH"; then
    fail_config "GC_NOW_EPOCH=${GC_NOW_EPOCH}"
  fi
  if [ -n "$GC_DISK_USED_PCT_OVERRIDE" ] && ! is_percent "$GC_DISK_USED_PCT_OVERRIDE"; then
    fail_config "GC_DISK_USED_PCT_OVERRIDE=${GC_DISK_USED_PCT_OVERRIDE}"
  fi
  if [ -z "$DOCKER_BIN" ] || [ -z "$HOST_LOCK" ]; then
    fail_config "DOCKER_BIN or HOST_LOCK empty"
  fi
}

resolve_disk_path() {
  if [ -n "$GC_DISK_PATH" ]; then
    printf '%s\n' "$GC_DISK_PATH"
    return 0
  fi
  local root
  root="$("$DOCKER_BIN" info --format '{{.DockerRootDir}}' 2>/dev/null || true)"
  if [ -n "$root" ]; then
    printf '%s\n' "$root"
    return 0
  fi
  printf '%s\n' /
}

# Real df reading. GC_DISK_USED_PCT_OVERRIDE, when set, replaces only the
# pre-clean sample so tests can force the emergency tier; the post-clean
# sample always comes from disk (or from the docker stand-in's df).
disk_used_pct() {
  local path="$1" sample="${2:-post}"
  if [ "$sample" = "pre" ] && [ -n "$GC_DISK_USED_PCT_OVERRIDE" ]; then
    printf '%s\n' "$GC_DISK_USED_PCT_OVERRIDE"
    return 0
  fi
  df -P "$path" | awk 'NR==2 { gsub(/%/, "", $5); print $5; exit }'
}

# Normal tier: remove unreferenced images whose LastTagTime is older than the
# retention window. Created is ignored. Missing LastTagTime is kept.
gc_normal() {
  local cutoff_epoch="$1"
  GC_CUTOFF_EPOCH="$cutoff_epoch" DOCKER_BIN="$DOCKER_BIN" python3 - <<'PY'
import os
import subprocess
import sys
from datetime import datetime, timezone

docker = os.environ["DOCKER_BIN"]
cutoff = int(os.environ["GC_CUTOFF_EPOCH"])

def run(args):
    proc = subprocess.run([docker, *args], check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise SystemExit(proc.returncode or 1)
    return proc.stdout

def parse_last_tag(raw):
    text = raw.strip()
    if not text or text in {"<no value>", "null"} or text.startswith("0001-01-01"):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Docker emits nanoseconds; datetime accepts microseconds.
    if "." in text:
        head, tail = text.split(".", 1)
        tz = ""
        for mark in ("+", "-"):
            idx = tail.find(mark)
            if idx > 0:
                tz = tail[idx:]
                tail = tail[:idx]
                break
        text = f"{head}.{tail[:6]}{tz}"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())

# docker ps --format '{{.Image}}' is the tag from container creation. After
# that tag moves or is removed, image inspect resolves a different id or
# fails the whole pass. container inspect .Image is the sha256 id the
# container is actually bound to.
cids = [line.strip() for line in run(["ps", "-aq"]).splitlines() if line.strip()]
referenced = set()
if cids:
    inspected = run(["container", "inspect", "--format", "{{.Image}}", *cids])
    for line in inspected.splitlines():
        image_id = line.strip()
        if not image_id:
            sys.stderr.write("host-image-gc container image id unreadable\n")
            raise SystemExit(1)
        referenced.add(image_id)

ids = [
    line.strip()
    for line in run(["image", "ls", "-aq", "--no-trunc"]).splitlines()
    if line.strip()
]
removed = 0
kept_missing = 0
kept_fresh = 0
kept_used = 0
for image_id in dict.fromkeys(ids):
    if image_id in referenced:
        kept_used += 1
        print(f"host-image-gc keep id={image_id} reason=container-ref", flush=True)
        continue
    raw = run(["image", "inspect", "--format", "{{.Metadata.LastTagTime}}", image_id]).strip()
    stamped = parse_last_tag(raw)
    if stamped is None:
        kept_missing += 1
        print(f"host-image-gc keep id={image_id} reason=last-tag-missing", flush=True)
        continue
    if stamped >= cutoff:
        kept_fresh += 1
        print(f"host-image-gc keep id={image_id} reason=last-tag-fresh", flush=True)
        continue
    run(["image", "rm", "-f", image_id])
    removed += 1
    print(f"host-image-gc remove id={image_id} last-tag-epoch={stamped}", flush=True)

run(["builder", "prune", "-f"])
print(
    "host-image-gc normal-summary "
    f"removed={removed} kept-used={kept_used} kept-fresh={kept_fresh} kept-missing={kept_missing}",
    flush=True,
)
PY
}

require_percent() {
  local used="$1" path="$2"
  is_disk_percent "$used" || {
    gc_log "host-image-gc-invalid-config disk-used=${used} path=${path}"
    return 1
  }
}

emergency_prune() {
  local reason="$1"
  gc_log "tier=emergency reason=${reason}"
  "$DOCKER_BIN" image prune -af
  "$DOCKER_BIN" builder prune -f
}

# Held-lock body. Runs under `timeout` inside the flock command so the lock
# fd closes when this process (or its group) dies.
gc_hold() {
  local disk_path used cutoff_epoch
  disk_path="$(resolve_disk_path)"
  used="$(disk_used_pct "$disk_path" pre)"
  require_percent "$used" "$disk_path"
  gc_log "disk-used-pct=${used} path=${disk_path} emergency=${GC_EMERGENCY_DISK_PCT}"

  if [ "$used" -ge "$GC_EMERGENCY_DISK_PCT" ]; then
    emergency_prune "disk-high-before"
  else
    if [ -n "$GC_NOW_EPOCH" ]; then
      cutoff_epoch=$(( GC_NOW_EPOCH - GC_RETENTION_HOURS * 3600 ))
    else
      cutoff_epoch=$(( $(date +%s) - GC_RETENTION_HOURS * 3600 ))
    fi
    gc_log "tier=normal cutoff-epoch=${cutoff_epoch} retention-hours=${GC_RETENTION_HOURS}"
    gc_normal "$cutoff_epoch"
  fi

  used="$(disk_used_pct "$disk_path" post)"
  require_percent "$used" "$disk_path"
  if [ "$used" -ge "$GC_ALERT_DISK_PCT" ]; then
    gc_log "host-image-gc-disk-still-high disk-used-pct=${used} alert=${GC_ALERT_DISK_PCT} path=${disk_path}"
    return 1
  fi
  gc_log "done disk-used-pct=${used} path=${disk_path}"
  return 0
}

main() {
  validate_config
  mkdir -p "$(dirname "$HOST_LOCK")"
  # flock's command is the whole critical section. Its exit status is the
  # command's status; exit 75 is reserved for "lock not acquired".
  local rc=0
  flock -w "$GC_LOCK_WAIT_SECONDS" -E 75 -x "$HOST_LOCK" \
    timeout --kill-after=5s "${GC_HOLD_TIMEOUT_SECONDS}s" \
    bash "$0" --hold \
    || rc=$?
  if [ "$rc" -eq 75 ]; then
    gc_log "host-image-gc-skipped-lock-busy lock=${HOST_LOCK} wait=${GC_LOCK_WAIT_SECONDS}"
    exit 0
  fi
  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
    gc_log "host-image-gc-timeout hold=${GC_HOLD_TIMEOUT_SECONDS} rc=${rc}"
    exit "$rc"
  fi
  exit "$rc"
}

if [ "${1:-}" = "--hold" ]; then
  gc_hold
  exit $?
fi
main
