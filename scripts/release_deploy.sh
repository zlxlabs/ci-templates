#!/usr/bin/env bash
# SSH-side atomic D3 release deployment for a group of immutable images.
#
# The CI job validates JSON and sends this script a restricted, tab-separated
# manifest.  This host-side code intentionally has no jq/Python dependency.
# Every image is pulled and retagged with D3_RELEASE_TAG before Compose applies
# the release group; bound config services then receive a targeted forced
# recreation. No mutable registry latest tag is ever used. The previous
# manifest and SHA are promoted only after all probes pass, and rollback
# restores the previous group before its probes.
set -u -o pipefail
unset COMPOSE_FILE

# REMOTE_SCRIPT_PATH must be assigned before ANY validation below that can
# exit the script (the first is RELEASE_MANIFEST's `:?` a few lines down).
# cleanup() (installed next, via the EXIT trap) references it unconditionally
# and unguarded; under `set -u`, reading a variable that was never assigned
# at all (not even to "") is a fatal "unbound variable" error, including
# inside a trap handler. RELEASE_TEMP_SCRIPT is an optional input, so `:-`
# here safely yields "" when unset — that empty value can never match
# cleanup()'s /tmp/d3-release-*.sh pattern, so behavior is unchanged; it just
# guarantees the variable is always bound by the time cleanup() can run.
REMOTE_SCRIPT_PATH="${RELEASE_TEMP_SCRIPT:-}"
REMOTE_FILES_LIB="${RELEASE_FILES_LIB:-}"
REMOTE_FILES_TAR="${RELEASE_FILES_TAR:-}"
STAGING_DIRS=()

log() { echo "[release] $*"; }
die() { log "ERROR: $*" >&2; return 1; }

cleanup() {
  local rc=$?
  # STAGING_PREFIX is derived from STATE_DIR/D3_RELEASE_TAG (assigned further
  # below, after their own required-variable checks) and is NOT assigned yet
  # at this point in the script. If D3_RELEASE_TAG or DEPLOY_DIR itself fails
  # its `:?` check, cleanup() runs via the EXIT trap while STAGING_PREFIX has
  # never been set — a bare reference would be a fatal unbound-variable error
  # under `set -u`, aborting cleanup() before it reaches the REMOTE_SCRIPT_PATH
  # / REMOTE_MANIFEST_PATH cleanup below. `${STAGING_PREFIX:-}` treats that
  # case as an empty prefix: the rm targets below (".manifest", ".env", etc.
  # with no prefix) never exist and were never going to, so this is a no-op,
  # not a behavior change, for every run that gets far enough to stage
  # anything real.
  rm -f -- "${STAGING_PREFIX:-}.manifest" "${STAGING_PREFIX:-}.env" "${STAGING_PREFIX:-}.sha" "${STAGING_PREFIX:-}.release" "${STAGING_PREFIX:-}.previous" 2>/dev/null || true
  local staging_dir
  for staging_dir in "${STAGING_DIRS[@]}"; do rm -rf -- "$staging_dir"; done
  # These are exact per-run paths supplied by the workflow; never glob /tmp.
  # The nonce now carries a repo-identity slug ahead of the numeric run fields
  # (P1-1: GITHUB_RUN_ID is only unique within a single repo, not across repos),
  # so this can no longer assume digits-only segments. Still anchored to the
  # exact fixed prefix/suffix and restricted to safe filename characters (no
  # `/`, `.`, or shell metacharacters) — a malformed value still cannot escape
  # /tmp or target an arbitrary file.
  if [[ "$REMOTE_SCRIPT_PATH" =~ ^/tmp/d3-release-[A-Za-z0-9_-]+\.sh$ ]]; then
    rm -f -- "$REMOTE_SCRIPT_PATH" 2>/dev/null || true
  fi
  if [[ "$REMOTE_FILES_LIB" =~ ^/tmp/d3-release-[A-Za-z0-9_-]+\.files\.sh$ ]]; then
    rm -f -- "$REMOTE_FILES_LIB" 2>/dev/null || true
  fi
  # REMOTE_MANIFEST_PATH is assigned immediately after RELEASE_MANIFEST's own
  # `:?` check below, so it is unset only if THAT specific check is what
  # fails. Guard with `:-` for the same reason as STAGING_PREFIX above: an
  # unset reference here would abort cleanup() with an unbound-variable error
  # instead of falling through to the lock-release and exit lines further
  # down. An empty value can never match the /tmp/d3-release-*.manifest
  # pattern, so this changes nothing once RELEASE_MANIFEST has passed.
  if [[ "${REMOTE_MANIFEST_PATH:-}" =~ ^/tmp/d3-release-[A-Za-z0-9_-]+\.manifest$ ]]; then
    rm -f -- "$REMOTE_MANIFEST_PATH" 2>/dev/null || true
  fi
  if [[ "$REMOTE_FILES_TAR" =~ ^/tmp/d3-release-[A-Za-z0-9_-]+\.files\.tar$ ]]; then
    rm -f -- "$REMOTE_FILES_TAR" 2>/dev/null || true
  fi
  if [[ -n "${LOCK_HELD:-}" ]]; then
    flock -u 9 2>/dev/null || true
  fi
  if [[ -n "${BUSY_LOCK_HELD:-}" ]]; then
    flock -u 8 2>/dev/null || true
  fi
  trap - EXIT INT TERM HUP
  exit "$rc"
}
on_signal() {
  PENDING_SIGNAL="$1"
  log "received ${1}; will finish current command and rollback without promotion"
}
trap cleanup EXIT
trap 'on_signal INT' INT
trap 'on_signal TERM' TERM
# OpenSSH sends SIGHUP (not INT/TERM) to the remote command's process group
# when the SSH transport drops. Without this trap, bash's default HUP
# disposition kills the script immediately mid-critical-section — no EXIT
# trap, no rollback — leaving the host on an unhealthy, unpromoted release.
# Route it through the exact same pending-signal -> rollback/cleanup path as
# INT/TERM; no new mechanism, just another signal into check_pending().
trap 'on_signal HUP' HUP

: "${RELEASE_MANIFEST:?RELEASE_MANIFEST required}"
REMOTE_MANIFEST_PATH="$RELEASE_MANIFEST"
: "${D3_RELEASE_TAG:?D3_RELEASE_TAG required}"
: "${DEPLOY_DIR:?DEPLOY_DIR required}"
: "${RELEASE_FILES_LIB:?RELEASE_FILES_LIB required}"
[[ -f "$RELEASE_FILES_LIB" && ! -L "$RELEASE_FILES_LIB" ]] || {
  log "release files library missing or not a regular file: $RELEASE_FILES_LIB" >&2
  exit 1
}
source "$RELEASE_FILES_LIB" || { log "could not load release files library" >&2; exit 1; }
release_files_init

STATE_DIR="${STATE_DIR:-${DEPLOY_DIR}/.deploy-state/release}"
HOST_LOCK="${HOST_LOCK:-/var/lock/fleet-deploy.lock}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
CURL_BIN="${CURL_BIN:-curl}"
ACR_REGISTRY="${ACR_REGISTRY:?ACR_REGISTRY required}"
ACR_NAMESPACE="${ACR_NAMESPACE:?ACR_NAMESPACE required}"

# See scripts/pull_and_deploy.sh for the measured retry-budget rationale.
PULL_RETRIES="${PULL_RETRIES:-6}"
PULL_RETRY_DELAY="${PULL_RETRY_DELAY:-10}"
HEALTHCHECK_RETRIES="${HEALTHCHECK_RETRIES:-5}"
HEALTHCHECK_INTERVAL="${HEALTHCHECK_INTERVAL:-3}"
HEALTHCHECK_WARMUP="${HEALTHCHECK_WARMUP:-5}"
HEALTHCHECK_TIMEOUT="${HEALTHCHECK_TIMEOUT:-5}"
EVIDENCE_TIMEOUT="${EVIDENCE_TIMEOUT:-20}"
RECONCILE_CMD_TIMEOUT="${RECONCILE_CMD_TIMEOUT:-60}"
BUSY_LOCK_FILE="${BUSY_LOCK_FILE:-}"
BUSY_LOCK_TIMEOUT="${BUSY_LOCK_TIMEOUT:-600}"
ONESHOT_SERVICES="${ONESHOT_SERVICES:-}"

GOOD_SHA_FILE="$STATE_DIR/last_good_sha"
GOOD_MANIFEST_FILE="$STATE_DIR/last_good_manifest"
GOOD_RELEASE_FILE="$STATE_DIR/last_good_release"
ENV_FILE="$DEPLOY_DIR/.d3-release.env"
LOCK_FD=9
STAGING_PREFIX="$STATE_DIR/.release-${D3_RELEASE_TAG}-$$"
PENDING_SIGNAL=""
ROLLBACK_MODE=0
# 1 only while the same-SHA recovery redeploy runs: excludes oneshot services.
SAME_SHA_RECOVERY=0
CURRENT_STAGED=0
MUTATED=0

[[ "$D3_RELEASE_TAG" =~ ^[0-9a-f]{12}$ ]] || {
  echo "[release] D3_RELEASE_TAG must be a 12-character lowercase git SHA" >&2
  exit 2
}
[[ "$ACR_REGISTRY" =~ ^[A-Za-z0-9.:-]+$ && "$ACR_NAMESPACE" =~ ^[A-Za-z0-9._-]+$ ]] || {
  echo "[release] unsafe ACR registry/namespace" >&2
  exit 2
}
[[ "$PULL_RETRIES" =~ ^[1-9][0-9]*$ && "$HEALTHCHECK_RETRIES" =~ ^[1-9][0-9]*$ ]] || {
  echo "[release] retry counts must be positive integers" >&2
  exit 2
}
[[ "$PULL_RETRY_DELAY" =~ ^[0-9]+$ && "$HEALTHCHECK_INTERVAL" =~ ^[0-9]+$ && "$HEALTHCHECK_WARMUP" =~ ^[0-9]+$ && "$HEALTHCHECK_TIMEOUT" =~ ^[1-9][0-9]*$ && "$RECONCILE_CMD_TIMEOUT" =~ ^[1-9][0-9]*$ ]] || {
  echo "[release] timing values must be non-negative/positive integers" >&2
  exit 2
}

check_pending() {
  (( ROLLBACK_MODE == 1 )) && return 0
  [[ -z "$PENDING_SIGNAL" ]] || return 130
  return 0
}

is_positive_integer() { [[ "$1" =~ ^[1-9][0-9]*$ ]]; }

validate_scalar() {
  local value="$1"
  [[ -n "$value" ]] || return 1
  [[ "$value" != *$'\n'* && "$value" != *$'\r'* && "$value" != *$'\t'* ]] || return 1
  return 0
}

probe_url_safe() {
  local value="$1" ch
  [[ "$value" == http://* || "$value" == https://* ]] || return 1
  # Keep this check in bash: the remote host only needs bash/docker/curl/flock.
  for ch in $' ' $'\t' $'\n' $'\r' ';' '|' '&' '$' '(' ')' '{' '}' '<' '>' '[' ']' '\\' '"' "'"; do
    [[ "$value" == *"$ch"* ]] && return 1
  done
  return 0
}

IMAGE_NAMES=()
IMAGE_REFS=()
PROBE_URLS=()
PROBE_STATUS=()
declare -A SEEN_IMAGE_NAMES=()

load_manifest() {
  local file="$1" line rest kind a b c mode compose_count=0
  local fields=()
  [[ -f "$file" ]] || { log "manifest not found: $file" >&2; return 1; }
  IMAGE_NAMES=(); IMAGE_REFS=(); PROBE_URLS=(); PROBE_STATUS=(); SEEN_IMAGE_NAMES=()
  FILE_PATHS=(); FILE_HASHES=(); FILE_MODES=(); SEEN_FILE_PATHS=(); FILE_STAGE_DIR=""
  local header_seen=0
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    fields=(); rest="$line"
    while [[ "$rest" == *$'\t'* ]]; do
      fields+=("${rest%%$'\t'*}")
      rest="${rest#*$'\t'}"
    done
    fields+=("$rest")
    kind="${fields[0]:-}"
    a="${fields[1]:-}"
    b="${fields[2]:-}"
    c="${fields[3]:-}"
    if [[ "$kind" == "D3_RELEASE_MANIFEST=1" ]]; then
      [[ "${#fields[@]}" -eq 1 ]] || { log "unexpected extra column in manifest header" >&2; return 1; }
      header_seen=1
      continue
    fi
    [[ "$header_seen" -eq 1 ]] || { log "manifest header missing" >&2; return 1; }
    case "$kind" in
      image)
        [[ "${#fields[@]}" -eq 3 ]] || { log "unexpected extra column in image record: $a" >&2; return 1; }
        validate_scalar "$a" || { log "unsafe image name in manifest" >&2; return 1; }
        validate_scalar "$b" || { log "unsafe image ref in manifest" >&2; return 1; }
        [[ "$a" =~ ^[a-z0-9][a-z0-9._-]{0,127}$ ]] || { log "invalid image name: $a" >&2; return 1; }
        [[ -z "${SEEN_IMAGE_NAMES[$a]+seen}" ]] || { log "duplicate image name: $a" >&2; return 1; }
        SEEN_IMAGE_NAMES["$a"]=1
        [[ "$b" != *$'\t'* ]] || { log "image ref contains a tab" >&2; return 1; }
        [[ "$b" =~ ^[a-z0-9][a-z0-9._-]{0,127}$ ]] || { log "manifest image ref must be a bare image name: $b" >&2; return 1; }
        [[ "$a" == "$b" ]] || { log "manifest image name/ref mismatch: $a vs $b" >&2; return 1; }
        IMAGE_NAMES+=("$a")
        IMAGE_REFS+=("$ACR_REGISTRY/$ACR_NAMESPACE/$b")
        ;;
      probe)
        [[ "${#fields[@]}" -eq 3 ]] || { log "unexpected extra column in probe record: $a" >&2; return 1; }
        validate_scalar "$a" || { log "unsafe probe URL" >&2; return 1; }
        probe_url_safe "$a" || { log "invalid probe URL: $a" >&2; return 1; }
        [[ "$b" =~ ^[1-5][0-9][0-9]$ ]] || { log "invalid probe status: $b" >&2; return 1; }
        PROBE_URLS+=("$a")
        PROBE_STATUS+=("$b")
        ;;
      file)
        [[ "${#fields[@]}" -eq 3 || "${#fields[@]}" -eq 4 ]] || { log "invalid file record column count in manifest: $a" >&2; return 1; }
        release_file_path_safe "$a" || { log "unsafe or forbidden file path in manifest: $a" >&2; return 1; }
        [[ "$b" =~ ^[0-9a-f]{64}$ ]] || { log "invalid file sha256 in manifest: $a" >&2; return 1; }
        if [[ "${#fields[@]}" -eq 3 ]]; then
          mode="0644"
        elif [[ "$c" == "0644" || "$c" == "0755" ]]; then
          mode="$c"
        else
          log "invalid file mode in manifest: $a ($c)" >&2
          return 1
        fi
        [[ -z "${SEEN_FILE_PATHS[$a]+seen}" ]] || { log "duplicate file path in manifest: $a" >&2; return 1; }
        SEEN_FILE_PATHS["$a"]=1
        FILE_PATHS+=("$a")
        FILE_HASHES+=("$b")
        FILE_MODES+=("$mode")
        is_compose_file_path "$a" && compose_count=$((compose_count + 1))
        ;;
      *) log "unknown manifest record: $kind" >&2; return 1 ;;
    esac
  done < "$file"
  [[ "$header_seen" -eq 1 && "${#IMAGE_NAMES[@]}" -gt 0 ]] || { log "manifest has no images" >&2; return 1; }
  [[ "${#PROBE_URLS[@]}" -gt 0 ]] || { log "manifest has no release probes" >&2; return 1; }
  if [[ "${#FILE_PATHS[@]}" -gt 0 ]]; then
    [[ "${#FILE_PATHS[@]}" -le 32 && "$compose_count" -eq 1 ]] || {
      log "file records must contain at most 32 paths and exactly one compose file" >&2
      return 1
    }
  fi
}

pull_and_retag() {
  local tag="$1" prefer_local="${2:-0}" i ref local_ref attempt
  for ((i = 0; i < ${#IMAGE_NAMES[@]}; i++)); do
    ref="${IMAGE_REFS[$i]}:${tag}"
    local_ref="${IMAGE_NAMES[$i]}:${tag}"
    if [[ "$prefer_local" -eq 1 ]]; then
      if "$DOCKER_BIN" image inspect "$ref" >/dev/null 2>&1; then
        "$DOCKER_BIN" tag "$ref" "$local_ref" || return 1
        check_pending || return 130
        continue
      elif "$DOCKER_BIN" image inspect "$local_ref" >/dev/null 2>&1; then
        log "using local immutable ${local_ref} for rollback"
        check_pending || return 130
        continue
      fi
    fi
    attempt=1
    while (( attempt <= PULL_RETRIES )); do
      if "$DOCKER_BIN" pull "$ref"; then break; fi
      log "pull ${ref} failed (${attempt}/${PULL_RETRIES})"
      check_pending || return 130
      if (( attempt == PULL_RETRIES )); then
        if "$DOCKER_BIN" image inspect "$ref" >/dev/null 2>&1; then
          log "registry unreachable but ${ref} already local — proceeding"
          break
        fi
        log "pull failed; compose will not run" >&2
        return 1
      fi
      sleep "$((PULL_RETRY_DELAY * attempt))"
      attempt=$((attempt + 1))
    done
    check_pending || return 130
    "$DOCKER_BIN" tag "$ref" "$local_ref" || {
      log "retag failed for ${ref}; compose will not run" >&2
      return 1
    }
    check_pending || return 130
  done
  return 0
}

# Lock-held docker bound. 124 = timeout → rc=5.
reconcile_docker() {
  timeout --kill-after=1s "${RECONCILE_CMD_TIMEOUT}s" "$DOCKER_BIN" "$@"
  local rc=$?
  if (( rc == 124 || rc == 137 )); then
    echo "::error::release image reconcile timed out after ${RECONCILE_CMD_TIMEOUT}s holding host lock" >&2
    return 124
  fi
  return "$rc"
}

compose_list_services() {
  local tag="$1" compose_args=(compose) config_rc=0 services=""
  compose_with_managed_file compose_args
  if [[ -f "$DEPLOY_DIR/.env" ]]; then
    compose_args+=(--env-file "$DEPLOY_DIR/.env")
  fi
  if [[ -f "$ENV_FILE" ]]; then
    compose_args+=(--env-file "$ENV_FILE")
  fi
  # stderr stays on the log. A rc=0 warning must not become a service name
  # that oneshot rollback then passes to `compose up` (ci-templates#137).
  services="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$tag" reconcile_docker "${compose_args[@]}" config --services)" || config_rc=$?
  (( config_rc == 124 )) && return 1
  if (( config_rc != 0 )); then
    log "compose config --services failed; compose up will not run" >&2
    return 1
  fi
  printf '%s\n' "$services"
  return 0
}

validate_oneshot_services() {
  local tag="$1" svc all_services=() invalid=() all_services_output=""
  [[ -z "$ONESHOT_SERVICES" ]] && return 0
  if ! all_services_output="$(compose_list_services "$tag")"; then
    return 1
  fi
  readarray -t all_services <<< "$all_services_output"
  declare -A _known=()
  for svc in "${all_services[@]}"; do
    [[ -n "$svc" ]] && _known["$svc"]=1
  done
  for svc in $ONESHOT_SERVICES; do
    [[ -n "${_known[$svc]+x}" ]] || invalid+=("$svc")
  done
  if [[ "${#invalid[@]}" -gt 0 ]]; then
    log "oneshot_services references unknown compose service(s): ${invalid[*]}" >&2
    return 1
  fi
  return 0
}

rollback_compose_services() {
  local tag="$1" svc all_services=() keep=() all_services_output=""
  if ! all_services_output="$(compose_list_services "$tag")"; then
    return 1
  fi
  readarray -t all_services <<< "$all_services_output"
  declare -A _skip=()
  for svc in $ONESHOT_SERVICES; do
    _skip["$svc"]=1
  done
  for svc in "${all_services[@]}"; do
    [[ -n "$svc" && -z "${_skip[$svc]+x}" ]] && keep+=("$svc")
  done
  if [[ "${#keep[@]}" -eq 0 ]]; then
    log "rollback refused: oneshot_services covers every compose service; nothing would remain to run" >&2
    return 1
  fi
  printf '%s\n' "${keep[@]}"
  return 0
}

# Post-promote identity check; caller maps non-zero to rc=5. Must hold fd9.
reconcile_release_images() {
  local svc image_name container_id cid_image_id expected_id expected_rc=0
  local all_services=() all_services_output="" non_oneshot_services=()
  local running_ids_detail="" compose_rc=0 compose_output=""
  local reconcile_rc=0 matched_running=0 saw_running_for_image=0 mismatch_details=""
  local compose_args=(compose)
  local -A oneshot_svc=()
  local svc_using_image=()

  if [[ "${#IMAGE_NAMES[@]}" -eq 0 ]]; then
    echo "::error::release image reconcile has no declared images" >&2
    return 1
  fi

  for svc in $ONESHOT_SERVICES; do
    [[ -n "$svc" ]] && oneshot_svc["$svc"]=1
  done

  if ! all_services_output="$(compose_list_services "$D3_RELEASE_TAG")"; then
    echo "::error::release image reconcile could not list compose services" >&2
    return 1
  fi
  readarray -t all_services <<< "$all_services_output"

  for svc in "${all_services[@]}"; do
    [[ -n "$svc" && -z "${oneshot_svc[$svc]+x}" ]] && non_oneshot_services+=("$svc")
  done

  if [[ "${#non_oneshot_services[@]}" -eq 0 ]]; then
    echo "::error::release image reconcile refused: oneshot_services covers every compose service; no long-running service is available for reconciliation; cannot prove this SHA is running in production; last_good_release has already been promoted to this SHA; this step does not trigger automatic rollback — manual host verification required" >&2
    return 1
  fi

  compose_with_managed_file compose_args
  if [[ -f "$DEPLOY_DIR/.env" ]]; then
    compose_args+=(--env-file "$DEPLOY_DIR/.env")
  fi
  if [[ -f "$ENV_FILE" ]]; then
    compose_args+=(--env-file "$ENV_FILE")
  fi

  # ci-templates#25: mapping comes from compose ps -a; config --images is multi-line under depends_on.
  local service_ps_output ps_rc=0
  service_ps_output="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$D3_RELEASE_TAG" reconcile_docker "${compose_args[@]}" ps -a --format '{{.Service}}\t{{.Image}}')" || ps_rc=$?
  (( ps_rc == 124 )) && return 1
  if (( ps_rc != 0 )); then
    echo "::error::release image reconcile could not list compose service images" >&2
    return 1
  fi

  local -A service_images_map=()
  local map_svc map_img
  while IFS=$'\t' read -r map_svc map_img; do
    [[ -n "$map_svc" && -n "$map_img" ]] || continue
    if [[ -n "${service_images_map[$map_svc]+x}" && "${service_images_map[$map_svc]}" != "$map_img" ]]; then
      # Replicas of one service on different images: no row may silently win.
      echo "::error::release image reconcile service ${map_svc} reports replicas on different images (${service_images_map[$map_svc]} and ${map_img}); last_good_release has already been promoted to this SHA; this step does not trigger automatic rollback — manual host verification required" >&2
      return 1
    fi
    service_images_map["$map_svc"]="$map_img"
  done <<< "$service_ps_output"

  for svc in "${non_oneshot_services[@]}"; do
    if [[ -z "${service_images_map[$svc]:-}" ]]; then
      echo "::error::release image reconcile service ${svc} has no image defined in compose config" >&2
      return 1
    fi
  done

  local rendered_config config_model_rc=0
  rendered_config="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$D3_RELEASE_TAG" reconcile_docker "${compose_args[@]}" config --format json)" || config_model_rc=$?
  (( config_model_rc == 124 )) && return 1
  (( config_model_rc == 0 )) || { echo "::error::release image reconcile could not render the compose model" >&2; return 1; }
  reconcile_stale_service_images "$rendered_config" "" "${non_oneshot_services[@]}" || return 1

  compose_output="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$D3_RELEASE_TAG" reconcile_docker "${compose_args[@]}" ps -q --status running "${non_oneshot_services[@]}")" || compose_rc=$?
  (( compose_rc == 124 )) && return 1
  if [[ "$compose_rc" -eq 0 ]]; then
    while IFS= read -r container_id; do
      [[ -n "$container_id" ]] || continue
      cid_image_id="$(reconcile_docker inspect "$container_id" --format '{{.Image}}')" || {
        (( $? == 124 )) && return 1
        running_ids_detail="${running_ids_detail}${container_id}=<inspect failed>"$'\n'
        continue
      }
      running_ids_detail="${running_ids_detail}${container_id}=${cid_image_id}"$'\n'
    done <<< "$compose_output"
  else
    running_ids_detail="<compose ps failed>"$'\n'
  fi
  [[ -n "$running_ids_detail" ]] || running_ids_detail="<none>"$'\n'

  for image_name in "${IMAGE_NAMES[@]}"; do
    expected_rc=0
    expected_id="$(reconcile_docker image inspect "${ACR_REGISTRY}/${ACR_NAMESPACE}/${image_name}:${D3_RELEASE_TAG}" --format '{{.Id}}')" || {
      expected_rc=$?
      (( expected_rc == 124 )) && return 1
      expected_id="<inspect failed>"
    }
    if [[ "$expected_rc" -eq 0 ]]; then
      [ -n "$expected_id" ] || { expected_id="<empty>"; expected_rc=1; }
    fi

    svc_using_image=()
    for svc in "${non_oneshot_services[@]}"; do
      if [[ "${service_images_map[$svc]}" == "${image_name}:${D3_RELEASE_TAG}" ]]; then
        svc_using_image+=("$svc")
      fi
    done

    matched_running=0
    saw_running_for_image=0
    mismatch_details=""
    for svc in "${svc_using_image[@]}"; do
      container_id="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$D3_RELEASE_TAG" reconcile_docker "${compose_args[@]}" ps -q --status running "$svc")" || {
        (( $? == 124 )) && return 1
        reconcile_rc=1
        mismatch_details="${mismatch_details}${svc}=<compose ps failed>; "
        continue
      }
      [[ -n "$container_id" ]] || continue
      saw_running_for_image=1
      # A scaled service returns one id per replica. A newline would make
      # inspect treat the second replica as a format argument.
      local replica_id replica_rc=0 replica_image_id=""
      while IFS= read -r replica_id; do
        [[ -n "$replica_id" ]] || continue
        replica_rc=0
        replica_image_id="$(reconcile_docker inspect "$replica_id" --format '{{.Image}}')" || {
          replica_rc=$?
          (( replica_rc == 124 )) && return 1
          mismatch_details="${mismatch_details}${svc}=${replica_id}:<inspect failed>; "
          continue
        }
        if [[ "$replica_image_id" == "$expected_id" ]]; then
          matched_running=1
        else
          mismatch_details="${mismatch_details}${svc}=${replica_id}:${replica_image_id}; "
        fi
      done <<< "$container_id"
    done

    echo "release image reconcile values:"
    printf '  image=%s\n' "$image_name"
    printf '  expected_id=%s\n' "$expected_id"
    printf '  running_ids=%s' "$running_ids_detail"

    if [[ "$expected_rc" -ne 0 ]]; then
      echo "::error::release image reconcile expected tag image is unavailable: ${ACR_REGISTRY}/${ACR_NAMESPACE}/${image_name}:${D3_RELEASE_TAG} (expected_id=${expected_id}); last_good_release has already been promoted to this SHA; this step does not trigger automatic rollback — manual host verification required" >&2
      reconcile_rc=1
      continue
    fi

    if [[ ${#svc_using_image[@]} -eq 0 ]]; then
      echo "::notice::release image reconcile skipped running check for ${image_name} (not referenced by any non-oneshot service)"
      continue
    fi

    if [[ "$matched_running" -eq 1 && -z "$mismatch_details" ]]; then
      echo "::notice::release image reconcile passed for ${image_name}: expected_id=${expected_id}"
      continue
    fi

    if [[ "$saw_running_for_image" -eq 0 ]]; then
      echo "::error::release image reconcile no running container uses ${image_name}:${D3_RELEASE_TAG} (expected_id=${expected_id}, running_ids=${running_ids_detail}); last_good_release has already been promoted to this SHA; this step does not trigger automatic rollback — manual host verification required" >&2
      reconcile_rc=1
      continue
    fi

    echo "::error::release image reconcile mismatch for ${image_name}: expected_id=${expected_id}, running=${mismatch_details}running_ids=${running_ids_detail}; last_good_release has already been promoted to this SHA; this step does not trigger automatic rollback — manual host verification required" >&2
    reconcile_rc=1
  done

  if [[ "$reconcile_rc" -ne 0 ]]; then
    return 1
  fi
  echo "::notice::release image reconcile passed for all declared images requiring running containers"
  return 0
}

oneshot_schema_hint() {
  [[ -n "$ONESHOT_SERVICES" ]] || return 0
  log "hint: this release may have run one-shot/migration services; the previous application version may be incompatible with the current database schema — manual verification required" >&2
}

probe_release() {
  local i attempt code curl_rc attempt_sequence
  (( ${#PROBE_URLS[@]} == 0 )) && { log "no release probes declared"; return 0; }
  check_pending || return 130
  sleep "$HEALTHCHECK_WARMUP"
  check_pending || return 130
  for ((i = 0; i < ${#PROBE_URLS[@]}; i++)); do
    attempt=1
    attempt_sequence=""
    while (( attempt <= HEALTHCHECK_RETRIES )); do
      check_pending || return 130
      curl_rc=0
      code="$("$CURL_BIN" -s -o /dev/null -w '%{http_code}' --max-time "$HEALTHCHECK_TIMEOUT" "${PROBE_URLS[$i]}" 2>/dev/null)" || curl_rc=$?
      [[ -n "$code" ]] || code="000"
      [[ -z "$attempt_sequence" ]] || attempt_sequence+=","
      attempt_sequence+="${code}(curl=${curl_rc})"
      check_pending || return 130
      if [[ "$code" == "${PROBE_STATUS[$i]}" && "$curl_rc" -eq 0 ]]; then break; fi
      if [[ "$code" == "${PROBE_STATUS[$i]}" ]]; then
        log "probe ${PROBE_URLS[$i]} got '${code}' but curl rc=${curl_rc} (transport incomplete) (${attempt}/${HEALTHCHECK_RETRIES})"
      else
        log "probe ${PROBE_URLS[$i]} got ${code}, want ${PROBE_STATUS[$i]} (${attempt}/${HEALTHCHECK_RETRIES})"
      fi
      if (( attempt == HEALTHCHECK_RETRIES )); then
        echo "[deploy][evidence] probe-attempts url=${PROBE_URLS[$i]} ${attempt_sequence}"
        return 1
      fi
      sleep "$HEALTHCHECK_INTERVAL"
      attempt=$((attempt + 1))
    done
    echo "[deploy][evidence] probe-attempts url=${PROBE_URLS[$i]} ${attempt_sequence}"
  done
  return 0
}

# 容器日志与 compose ps 的正文只落主机取证文件(#140)。本脚本的 stdout 会被
# workflow 原样 print 进公开仓的 Actions 日志,正文里可能有凭据或业务数据。
# 成功时向 stdout 输出一行 `file=<路径> lines=<行数>`;失败时打 warning 并返回 1,
# 由调用方降级成 file=unavailable。
#
# mktemp 在 umask 077 下原子创建:文件生来就是 0600、名字唯一、绝不覆盖已有文件。
#
# 与 scripts/pull_and_deploy.sh 的同名函数一致:两个车道本来就各自持有一份
# log/evidence 逻辑(刻意分叉的两个模板),这里不为了 DRY 新建第三个模块。
write_evidence_file() {
  local kind="$1" content="$2" path="" lines=0
  mkdir -p -- "$STATE_DIR" 2>/dev/null || true
  if ! path="$( umask 077; mktemp "${STATE_DIR}/evidence-${kind}-${D3_RELEASE_TAG}-XXXXXX.log" )"; then
    echo "::warning::failed to create ${kind} evidence file; its content is withheld from the log" >&2
    return 1
  fi
  if [[ -n "$content" ]] && ! printf '%s\n' "$content" >> "$path"; then
    echo "::warning::failed to write ${kind} evidence file" >&2
    return 1
  fi
  prune_evidence_files "$kind"
  if [[ -n "$content" ]]; then
    lines="$(printf '%s\n' "$content" | wc -l | tr -d ' ')"
  fi
  printf 'file=%s lines=%s' "$path" "$lines"
}

# 取证文件按 kind 只留最新 20 份(同上:不清理会无限堆积)。只按本函数写出的
# 文件名匹配,不碰 STATE_DIR 里别的东西。
prune_evidence_files() {
  local kind="$1" keep=20 path index=0
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    index=$((index + 1))
    [ "$index" -gt "$keep" ] || continue
    rm -f -- "$path" || true
  done < <(ls -1t -- "${STATE_DIR}/evidence-${kind}-"*.log 2>/dev/null)
}

promote() {
  local sha="$1" source="$2"
  mkdir -p "$STATE_DIR" || return 1
  # Prepare every artifact before the canonical commit point.  The canonical
  # file is the only authoritative release record; legacy files are merely
  # operator-facing compatibility views updated after its atomic rename.
  cp -- "$source" "${STAGING_PREFIX}.manifest" || return 1
  printf '%s\n' "$sha" > "${STAGING_PREFIX}.sha" || return 1
  {
    printf '%s\n' "$sha"
    cat -- "$source"
  } > "${STAGING_PREFIX}.release" || return 1

  # Commit point: same-directory rename is atomic.  If it fails, the previous
  # canonical file remains authoritative and callers must roll back runtime.
  if ! mv -f -- "${STAGING_PREFIX}.release" "$GOOD_RELEASE_FILE"; then
    log "canonical last_good_release commit failed; preserving previous release" >&2
    return 1
  fi

  # Best-effort legacy views.  A partial legacy refresh must never turn a
  # successful canonical commit into a deployment failure; future runs read
  # last_good_release first and can repair these views.
  if ! mv -f -- "${STAGING_PREFIX}.manifest" "$GOOD_MANIFEST_FILE"; then
    log "WARN: legacy last_good_manifest update failed; canonical release remains authoritative" >&2
  fi
  if ! mv -f -- "${STAGING_PREFIX}.sha" "$GOOD_SHA_FILE"; then
    log "WARN: legacy last_good_sha update failed; canonical release remains authoritative" >&2
  fi
  return 0
}

do_release() {
  local previous_sha="" previous_manifest="" current_rc=0 rollback_rc=0 rollback_healthy=0 first_line=1 line
  mkdir -p "$STATE_DIR" || return 1
  [[ -z "$PENDING_SIGNAL" ]] || return 130
  if [[ -f "$GOOD_RELEASE_FILE" ]]; then
    previous_manifest="${STAGING_PREFIX}.previous"
    : > "$previous_manifest" || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
      if [[ "$first_line" -eq 1 ]]; then
        previous_sha="$line"
        first_line=0
      else
        printf '%s\n' "$line" >> "$previous_manifest" || return 1
      fi
    done < "$GOOD_RELEASE_FILE"
    if [[ ! "$previous_sha" =~ ^[0-9a-f]{12}$ ]]; then
      log "ignoring malformed previous release SHA" >&2
      previous_sha=""
      previous_manifest=""
    fi
  elif [[ -f "$GOOD_SHA_FILE" && -f "$GOOD_MANIFEST_FILE" ]]; then
    previous_sha="$(<"$GOOD_SHA_FILE")"
    previous_manifest="$GOOD_MANIFEST_FILE"
    [[ "$previous_sha" =~ ^[0-9a-f]{12}$ ]] || previous_sha=""
  fi

  local skip_rc=0
  if [[ "$previous_sha" == "$D3_RELEASE_TAG" ]]; then
    release_files_skip_forward || skip_rc=$?
    if (( skip_rc == 124 )); then
      log "same-SHA running-image check timed out; refusing an unbounded redeploy" >&2
      return 1
    fi
    if (( skip_rc == 0 )); then
      log "this SHA already in last_good_release; skip forward deploy; reconcile only"
      return 0
    fi
    # Same-SHA recovery: the SHA already passed its probes, so its oneshot
    # services already ran. Never replay them on the recovery redeploy.
    SAME_SHA_RECOVERY=1
  fi

  release_files_deploy_current || current_rc=$?
  SAME_SHA_RECOVERY=0
  if (( current_rc != 0 )) || [[ -n "$PENDING_SIGNAL" ]]; then
    log "new release failed before health gate"
  else
    if probe_release && release_files_post_probe && check_pending; then
      # Ignore a second signal for the short canonical commit: once promotion
      # starts, both SHA and manifest move as one protected release decision.
      trap ':' INT TERM HUP
      # Narrow race: a signal can land in the gap between the check_pending()
      # above returning true and this trap actually being installed —
      # on_signal() is still the live handler during that gap, so
      # PENDING_SIGNAL may already be set even though every signal arriving
      # AFTER this line is now ignored. Recheck once more, now that the
      # window is closed, before committing to promote(): a cancellation
      # caught here must still take the rollback-without-promotion path
      # below, not be silently promoted.
      if check_pending; then
        if promote "$D3_RELEASE_TAG" "$RELEASE_MANIFEST"; then
          log "release ${D3_RELEASE_TAG} healthy; promoted atomically"
          return 0
        fi
        log "release ${D3_RELEASE_TAG} healthy but canonical promotion failed; rolling back" >&2
        current_rc=1
      else
        log "release ${D3_RELEASE_TAG} healthy but a cancel signal landed just before the promotion trap; rolling back" >&2
        current_rc=1
      fi
    else
      log "release ${D3_RELEASE_TAG} probe gate failed"
      current_rc=1
    fi
  fi

  if [[ -n "$previous_sha" && -n "$previous_manifest" && -f "$previous_manifest" && "$previous_sha" != "$D3_RELEASE_TAG" ]]; then
    # Files were already installed and the previous manifest has nothing to
    # restore. Replaying old images on the new compose would report a healthy
    # rollback of a topology that was never last-good (#139). Refuse before the
    # image-set comparison reloads the manifests. No file-backup state machine.
    if [[ "${FILES_INSTALLED:-0}" -eq 1 ]]; then
      # Any path this release already wrote must have a file record to restore.
      # One unrelated file record is not a backup of the other paths (#139).
      local previous_kind prev_relpath prev_hash prev_mode installed_path
      local -a missing_paths=()
      local -A prev_file_set=()
      while IFS=$'\t' read -r previous_kind prev_relpath prev_hash prev_mode || [[ -n "$previous_kind" ]]; do
        [[ "$previous_kind" == "file" && -n "$prev_relpath" ]] && prev_file_set["$prev_relpath"]=1
      done < "$previous_manifest"
      for installed_path in "${INSTALLED_FILE_PATHS[@]+"${INSTALLED_FILE_PATHS[@]}"}"; do
        [[ -n "$installed_path" ]] || continue
        [[ -n "${prev_file_set[$installed_path]+x}" ]] || missing_paths+=("$installed_path")
      done
      if [[ "${#missing_paths[@]}" -gt 0 ]]; then
        log "rollback refused: current release installed managed files but last good manifest has no file record for: ${missing_paths[*]}; manual intervention required, containers left as-is" >&2
        return 4
      fi
    fi
    # Rollback replays the PREVIOUS manifest's declared images via
    # deploy_group -> compose_release, but `compose up -d` always acts on the
    # full docker-compose.yml as it stands on the host right now. If the
    # declared image-name set changed between the previous good release and
    # this one (an image added, removed, or renamed), replaying only the old
    # manifest would roll back the services that are still declared while
    # silently leaving added/renamed services untouched (still on the new
    # image, never validated against the old manifest's identity gate at
    # all) -- a partial rollback that leaves the host in an inconsistent
    # state without this script ever reporting it as an error. Rolling back
    # across an image-set change is a documented, unsupported limitation
    # (see README/BACKLOG): compare the two declared sets BEFORE touching
    # anything and refuse outright on any mismatch, rather than let compose
    # silently apply a half-old, half-new group.
    local old_names=() cur_names=() name added=() removed=()
    if load_manifest "$previous_manifest"; then
      old_names=("${IMAGE_NAMES[@]}")
    fi
    if load_manifest "$RELEASE_MANIFEST"; then
      cur_names=("${IMAGE_NAMES[@]}")
    fi
    if [[ "${#old_names[@]}" -gt 0 && "${#cur_names[@]}" -gt 0 ]]; then
      declare -A _old_seen=() _cur_seen=()
      for name in "${old_names[@]}"; do _old_seen["$name"]=1; done
      for name in "${cur_names[@]}"; do _cur_seen["$name"]=1; done
      for name in "${cur_names[@]}"; do [[ -n "${_old_seen[$name]+x}" ]] || added+=("$name"); done
      for name in "${old_names[@]}"; do [[ -n "${_cur_seen[$name]+x}" ]] || removed+=("$name"); done
    fi
    if [[ "${#old_names[@]}" -eq 0 || "${#cur_names[@]}" -eq 0 || "${#added[@]}" -gt 0 || "${#removed[@]}" -gt 0 ]]; then
      log "rollback impossible: image set changed since last good release (added: ${added[*]:-none} / removed: ${removed[*]:-none}); manual intervention required, containers left as-is" >&2
    else
      log "rolling back complete image group to ${previous_sha}"
      local evidence_output evidence_rc evidence_note
      evidence_rc=0
      evidence_output="$(cd "$DEPLOY_DIR" && timeout --kill-after=1s "${EVIDENCE_TIMEOUT}s" \
        "$DOCKER_BIN" compose ps 2>&1)" || evidence_rc=$?
      if (( evidence_rc == 124 )); then
        log "[deploy][evidence] compose-ps timed out after ${EVIDENCE_TIMEOUT}s"
      elif (( evidence_rc != 0 )); then
        log "[deploy][evidence] compose-ps failed (rc=${evidence_rc})"
      fi
      evidence_note="$(write_evidence_file compose-ps "$evidence_output")" || evidence_note="file=unavailable lines=0"
      echo "[deploy][evidence] compose-ps ${evidence_note} rc=${evidence_rc}"

      evidence_rc=0
      evidence_output="$(cd "$DEPLOY_DIR" && timeout --kill-after=1s "${EVIDENCE_TIMEOUT}s" \
        "$DOCKER_BIN" compose logs --no-color --tail 100 2>&1)" || evidence_rc=$?
      if (( evidence_rc == 124 )); then
        log "[deploy][evidence] container-logs timed out after ${EVIDENCE_TIMEOUT}s"
      elif (( evidence_rc != 0 )); then
        log "[deploy][evidence] container-logs failed (rc=${evidence_rc})"
      fi
      evidence_note="$(write_evidence_file container-logs "$evidence_output")" || evidence_note="file=unavailable lines=0"
      echo "[deploy][evidence] container-logs ${evidence_note} rc=${evidence_rc}"

      # Once rollback starts, a second signal must not interrupt the group
      # transition or leave the host on a half-staged release.
      ROLLBACK_MODE=1
      trap ':' INT TERM HUP
      deploy_group "$previous_sha" "$previous_manifest" 0 1 || rollback_rc=$?
      if (( rollback_rc == 0 )); then
        if probe_release; then
          rollback_healthy=1
          log "rollback to ${previous_sha} healthy"
        else
          log "rollback compose succeeded but probes still fail" >&2
          oneshot_schema_hint
          rollback_rc=4
        fi
      else
        rollback_rc=4
        log "rollback failed; last_good remains ${previous_sha}" >&2
        oneshot_schema_hint
      fi
    fi
  else
    log "no previous good release available; refusing pseudo-rollback" >&2
  fi
  if (( MUTATED == 1 && (ROLLBACK_CONFIG_FAILED == 1 || rollback_healthy == 0) )); then
    return 4
  fi
  [[ -n "$PENDING_SIGNAL" ]] && return 130
  return 1
}

if [[ -n "$BUSY_LOCK_FILE" ]] && ! is_positive_integer "$BUSY_LOCK_TIMEOUT"; then
  log "BUSY_LOCK_TIMEOUT must be a positive integer, got: ${BUSY_LOCK_TIMEOUT}" >&2
  exit 1
fi

mkdir -p "$(dirname "$HOST_LOCK")" 2>/dev/null || true
exec 9>"$HOST_LOCK"
stage_current_release || exit $?
if [[ -n "$BUSY_LOCK_FILE" ]]; then
  if [[ ! -e "$BUSY_LOCK_FILE" ]]; then
    log "WARN: busy lock file ${BUSY_LOCK_FILE} missing; creating it" >&2
    mkdir -p "$(dirname "$BUSY_LOCK_FILE")" || exit 1
    : >> "$BUSY_LOCK_FILE" || exit 1
  fi
  exec 8<"$BUSY_LOCK_FILE" || exit 1
  BUSY_LOCK_HELD=1
  _deadline=$((SECONDS + BUSY_LOCK_TIMEOUT))
  while :; do
    check_pending || exit 130
    _remain=$(( _deadline - SECONDS ))
    if [[ "$_remain" -le 0 ]]; then
      log "service busy: deferred after ${BUSY_LOCK_TIMEOUT}s" >&2
      exit 3
    fi
    # Keep each external flock/sleep bounded so TERM is observed quickly;
    # SECONDS still enforces the full admission deadline.
    _slice="$_remain"
    [[ "$_slice" -gt 1 ]] && _slice=1
    _frc=0
    flock -w "$_slice" -x 8 || _frc=$?
    if [[ "$_frc" -ne 0 ]]; then
      check_pending || exit 130
      _remain=$(( _deadline - SECONDS ))
      if [[ "$_remain" -le 0 ]]; then
        log "service busy: deferred after ${BUSY_LOCK_TIMEOUT}s" >&2
        exit 3
      elif [[ "$_frc" -ne 1 ]]; then
        log "busy lock flock failed (rc=${_frc})" >&2
        exit 1
      fi
      continue
    fi
    check_pending || { flock -u 8 2>/dev/null || true; exit 130; }
    # Only rc=1 means genuine lock contention (host lock held by another deploy) —
    # the "release admission and retry" path below is only valid for that case.
    # Any other non-zero rc means flock itself failed (bad args, syscall error,
    # etc.) and is a real problem that must surface as an error, not be silently
    # treated as ordinary host-busy contention.
    _hrc=0; flock -n 9 || _hrc=$?
    if [[ "$_hrc" -eq 0 ]]; then
      check_pending || { flock -u 9 2>/dev/null || true; flock -u 8 2>/dev/null || true; exit 130; }
      break
    fi
    if [[ "$_hrc" -ne 1 ]]; then
      log "flock on host lock failed (rc=${_hrc} — not lock contention)" >&2
      flock -u 8 2>/dev/null || true
      exit 1
    fi
    # Never hold service admission while waiting for the host lock.
    flock -u 8 2>/dev/null || true
    check_pending || exit 130
    _nap=$(( _deadline - SECONDS )); [[ "$_nap" -gt 1 ]] && _nap=1
    if [[ "$_nap" -gt 0 ]]; then
      sleep "$_nap"
      check_pending || exit 130
    fi
  done
  log "busy lock + host lock acquired"
else
  flock 9 || exit 1
fi
LOCK_HELD=1
do_release
rc=$?
if (( rc == 0 )); then
  log "release image reconcile starting (host lock still held)"
  if ! reconcile_release_images; then
    echo "::error::release image reconcile assertion failed; deployment may have succeeded, but production image identity is not proven" >&2
    rc=5
  fi
fi
flock -u 9 2>/dev/null || true
LOCK_HELD=""
if [[ -n "$BUSY_LOCK_FILE" ]]; then
  flock -u 8 2>/dev/null || true
  BUSY_LOCK_HELD=""
fi
exit "$rc"
