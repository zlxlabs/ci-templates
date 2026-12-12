#!/usr/bin/env bash
# Release config-file host logic. This file only defines functions; the caller
# sources it from the nonce-scoped path shipped with every release invocation.

release_files_init() {
  FILE_PATHS=()
  FILE_HASHES=()
  FILE_MODES=()
  FILE_STAGE_DIR=""
  CURRENT_FILE_STAGE_DIR=""
  FORCE_RECREATE_SERVICES=()
  REPLACED_FILE_PATHS=()
  CURRENT_FILE_STAGE_FAILED=0
  ROLLBACK_CONFIG_FAILED=0
  # Survives load_manifest wiping FILE_PATHS, so the rollback guard can still
  # see exactly which paths this invocation already replaced (#139).
  FILES_INSTALLED=0
  INSTALLED_FILE_PATHS=()
  declare -gA SEEN_FILE_PATHS=()
}

release_file_path_safe() {
  local value="$1" allow_nested_compose="${2:-0}" part basename
  [[ "$value" =~ ^[A-Za-z0-9._/-]+$ && "$value" != /* && "$value" != */ && "$value" != -* ]] || return 1
  local parts=()
  IFS='/' read -r -a parts <<< "$value"
  for part in "${parts[@]}"; do
    [[ -n "$part" && "$part" != "." && "$part" != ".." ]] || return 1
    [[ "$part" != ".deploy-state" && "$part" != ".git" ]] || return 1
  done
  basename="${parts[${#parts[@]}-1]}"
  case "$basename" in
    .env|ops.env|.d3-release.env|*.env|docker-compose.override.yml|docker-compose.override.yaml|compose.override.yml|compose.override.yaml) return 1 ;;
  esac
  if [[ "$allow_nested_compose" -eq 0 && "$value" == */* ]]; then
    case "$basename" in
      docker-compose.yml|docker-compose.yaml|compose.yml|compose.yaml) return 1 ;;
    esac
  fi
  return 0
}

is_compose_file_path() {
  local value="$1" allow_nested="${2:-0}"
  if [[ "$allow_nested" -eq 1 ]]; then
    value="${value##*/}"
  fi
  case "$value" in
    docker-compose.yml|docker-compose.yaml|compose.yml|compose.yaml) return 0 ;;
    *) return 1 ;;
  esac
}

# The compose file whose bytes this release verified. Compose's own search would
# otherwise read a same-named file already sitting in the deploy root, so every
# compose invocation must name this path explicitly (ci-templates#113 F2).
managed_compose_file() {
  local relpath
  for relpath in "${FILE_PATHS[@]}"; do
    if is_compose_file_path "$relpath" "${ROLLBACK_MODE:-0}"; then
      printf '%s\n' "$relpath"
      return 0
    fi
  done
  return 1
}

# Name the managed compose file, then re-add a host override. An explicit -f
# disables Compose's automatic override merge, so the override must be named too.
compose_with_managed_file() {
  local -n _compose_args="$1"
  local relpath override
  relpath="$(managed_compose_file)" || return 0
  _compose_args+=(-f "$relpath")
  for override in docker-compose.override.yml docker-compose.override.yaml compose.override.yml compose.override.yaml; do
    if [[ -f "$DEPLOY_DIR/$override" ]]; then
      _compose_args+=(-f "$override")
      return 0
    fi
  done
}

# Rendered image of one service from `docker compose config --format json`.
# The comparison is the whole rendered string, so a service still running a
# renamed repository is stale even when its image name matches nothing declared
# (ci-templates#113 gate: correctness.stale-image-repository).
rendered_service_image() {
  local config_json="$1" service="$2"
  RENDERED_SERVICE="$service" python3 -I -c '
import json, os, sys
payload = json.load(sys.stdin)
image = payload["services"][os.environ["RENDERED_SERVICE"]]["image"]
if not isinstance(image, str) or not image:
    sys.exit(1)
sys.stdout.write(image)
' <<< "$config_json"
}

# Fail when any long-running service's live Image differs from the image
# Compose renders for this release. Third-party images pass when both sides
# name the same reference. One-shot services are absent from the argument list.
reconcile_stale_service_images() {
  local config_json="$1"
  shift 2
  local stale=() svc rendered evidence_pairs=() evidence_str
  for svc in "$@"; do
    evidence_pairs+=("${svc}=${service_images_map[$svc]}")
  done
  evidence_str="$(IFS=','; echo "${evidence_pairs[*]}")"
  echo "[release][evidence] service_images: ${evidence_str}"
  for svc in "$@"; do
    [[ -n "${service_images_map[$svc]:-}" ]] || {
      echo "::error::release image reconcile service ${svc} has no image defined in compose config" >&2
      return 1
    }
    rendered="$(rendered_service_image "$config_json" "$svc")" || {
      echo "::error::release image reconcile could not render the declared image for ${svc}" >&2
      return 1
    }
    if [[ "$rendered" != "${service_images_map[$svc]}" ]]; then
      stale+=("${svc} declared=${rendered} actual=${service_images_map[$svc]}")
    fi
  done
  if [[ "${#stale[@]}" -gt 0 ]]; then
    local stale_str
    stale_str="$(IFS=', '; echo "${stale[*]}")"
    echo "::error::release image reconcile long-running service image is not ${D3_RELEASE_TAG}: ${stale_str}; last_good_release has already been promoted to this SHA; this step does not trigger automatic rollback — manual host verification required" >&2
    return 1
  fi
  return 0
}

sha256_file() {
  local output
  output="$(sha256sum < "$1")" || return 1
  printf '%s\n' "${output%% *}"
}

verify_file_set() {
  local root="$1" relpath expected expected_mode actual actual_mode raw_mode path i
  for ((i = 0; i < ${#FILE_PATHS[@]}; i++)); do
    relpath="${FILE_PATHS[$i]}"
    expected="${FILE_HASHES[$i]}"
    expected_mode="${FILE_MODES[$i]:-0644}"
    path="$root/$relpath"
    actual="missing"
    actual_mode="missing"
    if [[ -f "$path" && ! -L "$path" ]]; then
      actual="$(sha256_file "$path")" || actual="unreadable"
      if raw_mode="$(stat -c '%a' "$path" 2>/dev/null)" && [[ "$raw_mode" =~ ^[0-7]{1,4}$ ]]; then
        actual_mode="$(printf '%04o' "0${raw_mode}")"
      else
        actual_mode="unreadable"
      fi
    fi
    if [[ "$actual" == "$expected" && "$actual_mode" == "$expected_mode" ]]; then
      echo "[release][config-verify] path=$relpath sha256=$expected mode=$expected_mode result=ok"
    else
      echo "[release][config-verify] path=$relpath expected=$expected actual=$actual expected_mode=$expected_mode actual_mode=$actual_mode result=mismatch" >&2
      echo "::error::release config verify mismatch path=$relpath expected=$expected actual=$actual expected_mode=$expected_mode actual_mode=$actual_mode" >&2
      return 1
    fi
  done
  return 0
}

prepare_release_files() {
  local sha="$1" tar_path="$2" stage_root="$3" cache_tar="${4:-}" listing="" member relpath expected_mode path component i
  [[ "${#FILE_PATHS[@]}" -gt 0 ]] || { FILE_STAGE_DIR=""; return 0; }
  [[ -f "$tar_path" && ! -L "$tar_path" ]] || { log "release files tar missing or not a regular file: $tar_path" >&2; return 1; }
  STAGING_DIRS+=("$stage_root")
  mkdir -p "$stage_root" || return 1
  listing="$(tar -tf "$tar_path")" || { log "could not list release files tar" >&2; return 1; }
  local members=()
  if [[ -n "$listing" ]]; then readarray -t members <<< "$listing"; fi
  [[ "${#members[@]}" -eq "${#FILE_PATHS[@]}" ]] || { log "release files tar member count does not match manifest" >&2; return 1; }
  declare -A seen_members=()
  for member in "${members[@]}"; do
    release_file_path_safe "$member" "${ROLLBACK_MODE:-0}" || { log "unsafe member in release files tar: $member" >&2; return 1; }
    [[ -z "${seen_members[$member]+x}" ]] || { log "duplicate member in release files tar: $member" >&2; return 1; }
    seen_members["$member"]=1
  done
  for ((i = 0; i < ${#FILE_PATHS[@]}; i++)); do
    relpath="${FILE_PATHS[$i]}"
    expected_mode="${FILE_MODES[$i]:-0644}"
    [[ -n "${seen_members[$relpath]+x}" ]] || { log "release files tar is missing manifest member: $relpath" >&2; return 1; }
    path="$stage_root"
    IFS='/' read -r -a components <<< "$relpath"
    for component in "${components[@]::${#components[@]}-1}"; do
      path="$path/$component"
      [[ ! -L "$path" ]] || { log "symlink in release files staging path: $relpath" >&2; return 1; }
    done
    tar --no-same-owner --no-same-permissions -xf "$tar_path" -C "$stage_root" -- "$relpath" || { log "could not extract release file: $relpath" >&2; return 1; }
    path="$stage_root/$relpath"
    [[ -f "$path" && ! -L "$path" ]] || { log "release tar member is not a regular file: $relpath" >&2; return 1; }
    chmod "$expected_mode" "$path" || { log "could not set mode $expected_mode on staged release file: $relpath" >&2; return 1; }
  done
  FILE_STAGE_DIR="$stage_root"
  verify_file_set "$FILE_STAGE_DIR" || return 1
  if [[ -n "$cache_tar" ]]; then
    mkdir -p "$STATE_DIR/files" || return 1
    [[ ! -L "$cache_tar" ]] || { log "release files cache path is a symlink: $cache_tar" >&2; return 1; }
    cp -- "$tar_path" "$cache_tar" || return 1
  fi
  return 0
}

verify_live_files() {
  [[ "${#FILE_PATHS[@]}" -gt 0 ]] || return 0
  verify_file_set "$DEPLOY_DIR"
}

install_release_files() {
  local sha="$1" i relpath expected_mode staged target parent parent_real deploy_real basename temp
  REPLACED_FILE_PATHS=(); FORCE_RECREATE_SERVICES=()
  [[ "${#FILE_PATHS[@]}" -gt 0 ]] || return 0
  [[ -n "$FILE_STAGE_DIR" ]] || { log "release file staging directory is unavailable" >&2; return 1; }
  deploy_real="$(realpath -e -- "$DEPLOY_DIR")" || { log "deploy directory cannot be resolved" >&2; return 1; }
  for ((i = 0; i < ${#FILE_PATHS[@]}; i++)); do
    relpath="${FILE_PATHS[$i]}"
    expected_mode="${FILE_MODES[$i]:-0644}"
    staged="$FILE_STAGE_DIR/$relpath"
    target="$DEPLOY_DIR/$relpath"
    parent="${target%/*}"
    basename="${target##*/}"
    if [[ -L "$target" ]]; then
      echo "[release][config-install] path=$relpath result=symlink-refused" >&2
      return 1
    fi
    [[ -d "$parent" ]] || {
      echo "[release][config-install] path=$relpath result=not-writable" >&2
      return 1
    }
    parent_real="$(realpath -e -- "$parent")" || {
      echo "[release][config-install] path=$relpath result=not-writable" >&2
      return 1
    }
    [[ "$parent_real" == "$deploy_real" || "$parent_real" == "$deploy_real/"* ]] || {
      log "release config target escapes deploy directory: $relpath" >&2
      return 1
    }
    if [[ ! -w "$parent_real" || ( -e "$target" && ! -f "$target" ) ]]; then
      echo "[release][config-install] path=$relpath result=not-writable" >&2
      return 1
    fi
    temp="$parent_real/.${basename}.${sha}.tmp"
    if [[ -e "$temp" || -L "$temp" ]]; then
      echo "[release][config-install] path=$relpath result=not-writable" >&2
      return 1
    fi
    cp -- "$staged" "$temp" || {
      rm -f -- "$temp"
      echo "[release][config-install] path=$relpath result=not-writable" >&2
      return 1
    }
    chmod "$expected_mode" "$temp" || {
      rm -f -- "$temp"
      echo "[release][config-install] path=$relpath result=not-writable" >&2
      return 1
    }
    mv -f -- "$temp" "$target" || {
      rm -f -- "$temp"
      echo "[release][config-install] path=$relpath result=not-writable" >&2
      return 1
    }
    MUTATED=1
    FILES_INSTALLED=1
    INSTALLED_FILE_PATHS+=("$relpath")
    echo "[release][config-install] path=$relpath result=replaced"
    if ! is_compose_file_path "$relpath" "${ROLLBACK_MODE:-0}"; then REPLACED_FILE_PATHS+=("$relpath"); fi
  done
  return 0
}

find_bound_services() {
  local tag="${1:-${D3_RELEASE_TAG:-}}"
  local running="" container output service source source_real source_prefix target target_real relpath
  FORCE_RECREATE_SERVICES=()
  [[ "${#REPLACED_FILE_PATHS[@]}" -gt 0 ]] || return 0
  local compose_args=(compose)
  compose_with_managed_file compose_args
  if [[ -f "$DEPLOY_DIR/.env" ]]; then compose_args+=(--env-file "$DEPLOY_DIR/.env"); fi
  if [[ -n "${ENV_FILE:-}" && -f "$ENV_FILE" ]]; then compose_args+=(--env-file "$ENV_FILE"); fi
  running="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$tag" "$DOCKER_BIN" "${compose_args[@]}" ps -q)" || {
    log "could not list running containers for bind-mount detection" >&2
    return 1
  }
  declare -A seen_services=() oneshot_services=()
  for service in ${ONESHOT_SERVICES:-}; do oneshot_services["$service"]=1; done
  while IFS= read -r container; do
    [[ -n "$container" ]] || continue
    output="$("$DOCKER_BIN" inspect "$container" --format '{{index .Config.Labels "com.docker.compose.service"}}{{range .Mounts}}{{if eq .Type "bind"}}{{printf "\n%s" .Source}}{{end}}{{end}}')" || {
      log "docker inspect failed during bind-mount detection for $container" >&2
      return 1
    }
    [[ -n "$output" ]] || { log "docker inspect returned no bind-mount metadata for $container" >&2; return 1; }
    local inspect_lines=()
    readarray -t inspect_lines <<< "$output"
    service="${inspect_lines[0]:-}"
    [[ "$service" =~ ^[A-Za-z0-9_.-]+$ ]] || {
      log "running container $container has no valid docker compose service label" >&2
      return 1
    }
    [[ -z "${oneshot_services[$service]+x}" ]] || continue
    for source in "${inspect_lines[@]:1}"; do
      [[ -n "$source" ]] || continue
      source_real="$(realpath -e -- "$source")" || { log "could not resolve inspected bind source: $source" >&2; return 1; }
      for relpath in "${REPLACED_FILE_PATHS[@]}"; do
        target="$DEPLOY_DIR/$relpath"
        target_real="$(realpath -e -- "$target")" || { log "could not resolve replaced release file: $relpath" >&2; return 1; }
        source_prefix="${source_real%/}"
        if [[ ( "$source_real" == "$target_real" || "$target_real" == "$source_prefix/"* ) && -z "${seen_services[$service]+x}" ]]; then
          seen_services["$service"]=1
          FORCE_RECREATE_SERVICES+=("$service")
        fi
      done
    done
  done <<< "$running"
  return 0
}

report_compose_override() {
  if [[ -f "$DEPLOY_DIR/docker-compose.override.yml" ]]; then
    echo "[release][config-override] path=docker-compose.override.yml result=detected-untouched"
  else
    echo "[release][config-override] path=docker-compose.override.yml result=absent"
  fi
}

compose_release() {
  local tag="$1" env_tmp="${STAGING_PREFIX}.env"
  check_pending || return 130
  printf 'D3_RELEASE_TAG=%s\n' "$tag" > "$env_tmp" || return 1
  mv -f -- "$env_tmp" "$ENV_FILE" || return 1
  local compose_args=(compose)
  compose_with_managed_file compose_args
  if [[ -f "$DEPLOY_DIR/.env" ]]; then compose_args+=(--env-file "$DEPLOY_DIR/.env"); fi
  compose_args+=(--env-file "$ENV_FILE")
  local rendered_images config_rc=0 image_ref found_any line
  rendered_images="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$tag" "$DOCKER_BIN" "${compose_args[@]}" config --images)" || config_rc=$?
  if (( config_rc != 0 )); then
    log "compose config --images failed; compose up will not run" >&2
    return 1
  fi
  for image_name in "${IMAGE_NAMES[@]}"; do
    image_ref="${image_name}:${tag}"
    found_any=0
    while IFS= read -r line; do
      [[ -n "$line" ]] || continue
      if [[ "$line" == "${image_name}:"* ]]; then
        found_any=1
        if [[ "$line" != "$image_ref" ]]; then
          log "compose identity gate: ${image_name} has a stray reference (${line}), expected ${image_ref}; compose up will not run" >&2
          return 1
        fi
      fi
    done <<< "$rendered_images"
    if (( found_any == 0 )); then
      log "compose identity gate missing ${image_ref}; compose up will not run" >&2
      return 1
    fi
  done
  check_pending || return 130
  if [[ "$ROLLBACK_MODE" -eq 0 ]]; then validate_oneshot_services "$tag" || return 1; fi
  local rollback_services=() _svc_list="" _list_rc=0 recovery="${SAME_SHA_RECOVERY:-0}"
  if [[ ( "$ROLLBACK_MODE" -eq 1 || "$recovery" -eq 1 ) && -n "$ONESHOT_SERVICES" ]]; then
    (( recovery == 1 )) && log "same-SHA recovery redeploy excludes oneshot services: ${ONESHOT_SERVICES}"
    _svc_list="$(rollback_compose_services "$tag")" || _list_rc=$?
    (( _list_rc == 0 )) || return 1
    readarray -t rollback_services <<< "$_svc_list"
  fi
  compose_args+=(up -d)
  if [[ "${#rollback_services[@]}" -gt 0 ]]; then
    compose_args+=(--no-deps "${rollback_services[@]}")
  fi
  local compose_rc=0
  (cd "$DEPLOY_DIR" || exit 200; D3_RELEASE_TAG="$tag" "$DOCKER_BIN" "${compose_args[@]}") || compose_rc=$?
  (( compose_rc != 200 )) && MUTATED=1
  (( compose_rc == 0 )) || return "$compose_rc"
  check_pending || return 130
  if [[ "${#FORCE_RECREATE_SERVICES[@]}" -gt 0 ]]; then
    local selected_services=() svc allowed rollback_svc
    for svc in "${FORCE_RECREATE_SERVICES[@]}"; do
      allowed=1
      if [[ "${#rollback_services[@]}" -gt 0 ]]; then
        allowed=0
        for rollback_svc in "${rollback_services[@]}"; do [[ "$svc" == "$rollback_svc" ]] && allowed=1; done
      fi
      [[ "$allowed" -eq 1 ]] && selected_services+=("$svc")
    done
    if [[ "${#selected_services[@]}" -gt 0 ]]; then
      local force_args=(compose)
      compose_with_managed_file force_args
      if [[ -f "$DEPLOY_DIR/.env" ]]; then force_args+=(--env-file "$DEPLOY_DIR/.env"); fi
      force_args+=(--env-file "$ENV_FILE" up -d --no-deps --force-recreate "${selected_services[@]}")
      compose_rc=0
      (cd "$DEPLOY_DIR" || exit 200; D3_RELEASE_TAG="$tag" "$DOCKER_BIN" "${force_args[@]}") || compose_rc=$?
      (( compose_rc != 200 )) && MUTATED=1
      if (( compose_rc != 0 )); then
        log "release-config-recreate failed for services ${selected_services[*]} (rc=${compose_rc})" >&2
        return "$compose_rc"
      fi
    fi
  fi
  check_pending || return 130
  return 0
}

# Out-of-lock staging can sit behind the busy lock for minutes, and a host
# image GC (which must hold HOST_LOCK, see README) could still have reclaimed
# the staged tags before this deploy won the lock. Re-verify every declared
# image inside the lock: both the ACR full name (needed by
# reconcile_release_images) and the local short name (needed by compose up
# without a docker.io fallback) must exist locally; restore whatever vanished.
# This file deliberately contains zero image-deletion code — the GC contract
# is documented in README (host image GC section).
ensure_staged_release_images() {
  local sha="$1" i ref local_ref attempt ref_present=0 local_present=0
  for ((i = 0; i < ${#IMAGE_NAMES[@]}; i++)); do
    ref="${IMAGE_REFS[$i]}:${sha}"
    local_ref="${IMAGE_NAMES[$i]}:${sha}"
    ref_present=0; "$DOCKER_BIN" image inspect "$ref" >/dev/null 2>&1 || ref_present=$?
    local_present=0; "$DOCKER_BIN" image inspect "$local_ref" >/dev/null 2>&1 || local_present=$?
    if (( ref_present == 0 && local_present == 0 )); then continue; fi
    if (( ref_present == 0 )); then
      "$DOCKER_BIN" tag "$ref" "$local_ref" || {
        echo "::error::release-staged-image-restore-failed image=${local_ref} action=retag" >&2
        return 1
      }
      echo "[release][staged-verify] release-staged-image-restored image=${local_ref} action=retag"
      continue
    fi
    attempt=1
    while (( attempt <= PULL_RETRIES )); do
      if "$DOCKER_BIN" pull "$ref"; then break; fi
      log "pull ${ref} failed (${attempt}/${PULL_RETRIES})"
      check_pending || return 130
      if (( attempt == PULL_RETRIES )); then
        echo "::error::release-staged-image-restore-failed image=${ref} action=pull" >&2
        return 1
      fi
      sleep "$((PULL_RETRY_DELAY * attempt))"
      attempt=$((attempt + 1))
    done
    check_pending || return 130
    "$DOCKER_BIN" tag "$ref" "$local_ref" || {
      echo "::error::release-staged-image-restore-failed image=${local_ref} action=retag" >&2
      return 1
    }
    echo "[release][staged-verify] release-staged-image-restored image=${ref} action=pull-retag"
  done
  return 0
}

deploy_group() {
  local sha="$1" manifest="$2" staged="${3:-0}" prefer_local="${4:-0}"
  load_manifest "$manifest" "$ROLLBACK_MODE" || return 1
  check_pending || return 130
  if [[ "$sha" == "$D3_RELEASE_TAG" && "$staged" -eq 1 ]]; then FILE_STAGE_DIR="$CURRENT_FILE_STAGE_DIR"; fi
  if [[ "${#FILE_PATHS[@]}" -gt 0 && -z "$FILE_STAGE_DIR" ]]; then
    local stage_root="$STATE_DIR/.release-${sha}-$$"
    if [[ "$ROLLBACK_MODE" -eq 1 ]]; then
      if ! prepare_release_files "$sha" "$STATE_DIR/files/${sha}.tar" "$stage_root/files"; then
        ROLLBACK_CONFIG_FAILED=1
        echo "[release][config-rollback] sha=$sha result=missing-tar" >&2
        return 4
      fi
    else
      prepare_release_files "$sha" "$REMOTE_FILES_TAR" "$stage_root/files" || return 1
    fi
  fi
  if [[ "$ROLLBACK_MODE" -eq 1 && "${#FILE_PATHS[@]}" -eq 0 ]]; then
    echo "[release][config-rollback] sha=$sha result=skipped-no-file-records"
  fi
  if [[ "$staged" -eq 0 ]]; then
    pull_and_retag "$sha" "$prefer_local" || return 1
  else
    ensure_staged_release_images "$sha" || return 1
  fi
  install_release_files "$sha" || return 1
  verify_live_files || return 1
  if [[ "$ROLLBACK_MODE" -eq 1 && "${#FILE_PATHS[@]}" -gt 0 ]]; then echo "[release][config-rollback] sha=$sha result=restored"; fi
  find_bound_services "$sha" || return 1
  report_compose_override
  compose_release "$sha" || return 1
}

stage_current_release() {
  check_pending || return 130
  load_manifest "$RELEASE_MANIFEST" || return 1
  check_pending || return 130
  pull_and_retag "$D3_RELEASE_TAG" 0 || return 1
  check_pending || return 130
  if [[ "${#FILE_PATHS[@]}" -gt 0 ]]; then
    local stage_root="$STATE_DIR/.release-${D3_RELEASE_TAG}-$$"
    if ! prepare_release_files "$D3_RELEASE_TAG" "$REMOTE_FILES_TAR" "$stage_root/files" "$STATE_DIR/files/${D3_RELEASE_TAG}.tar"; then
      CURRENT_FILE_STAGE_FAILED=1
    else
      CURRENT_FILE_STAGE_DIR="$FILE_STAGE_DIR"
    fi
  else
    FILE_STAGE_DIR=""
  fi
  CURRENT_STAGED=1
}

release_files_deploy_current() {
  if [[ "$CURRENT_FILE_STAGE_FAILED" -eq 1 ]]; then
    log "release file staging failed before live mutation" >&2
    return 1
  fi
  deploy_group "$D3_RELEASE_TAG" "$RELEASE_MANIFEST" "$CURRENT_STAGED"
}

# last_good_release is a past success. Skip only when every long-running
# service has exactly its desired running replicas, each on the rendered
# image id. Exited containers and a matching tag string do not count.
# 0 = match, 1 = mismatch (redeploy), 124 = docker timeout (never redeploy).
release_running_images_match() {
  local tag="$D3_RELEASE_TAG" compose_args=(compose) services_output="" config_json=""
  local config_rc=0 model_rc=0 parse_rc=0 ps_rc=0 inspect_rc=0 running_count=0 stale_ref=0
  local svc rendered svc_expected_id cid cid_image_id cids_output="" ref expected_id i repo_part
  local class_svc class_image class_rep model_output="" ps_svc ps_img
  local -A oneshot_svc=() expected_id_by_ref=() rendered_by_svc=() desired=() seen_in_ps=()
  local non_oneshot=()
  compose_with_managed_file compose_args
  if [[ -f "$DEPLOY_DIR/.env" ]]; then compose_args+=(--env-file "$DEPLOY_DIR/.env"); fi
  if [[ -n "${ENV_FILE:-}" && -f "$ENV_FILE" ]]; then compose_args+=(--env-file "$ENV_FILE"); fi
  services_output="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$tag" reconcile_docker "${compose_args[@]}" config --services)" || config_rc=$?
  (( config_rc == 124 )) && return 124
  if (( config_rc != 0 )); then
    log "same-SHA running-image check could not list services; redeploying" >&2
    return 1
  fi
  for svc in $ONESHOT_SERVICES; do [[ -n "$svc" ]] && oneshot_svc["$svc"]=1; done
  while IFS= read -r svc; do
    [[ -n "$svc" && -z "${oneshot_svc[$svc]+x}" ]] && non_oneshot+=("$svc")
  done <<< "$services_output"
  if [[ "${#non_oneshot[@]}" -eq 0 ]]; then
    log "same-SHA running-image check has no long-running service; redeploying" >&2
    return 1
  fi
  for ((i = 0; i < ${#IMAGE_NAMES[@]}; i++)); do
    ref="${IMAGE_REFS[$i]}:${tag}"
    expected_id=""
    inspect_rc=0
    expected_id="$(reconcile_docker image inspect "$ref" --format '{{.Id}}')" || inspect_rc=$?
    (( inspect_rc == 124 )) && return 124
    if (( inspect_rc != 0 )) || [[ -z "$expected_id" ]]; then
      log "same-SHA running-image check could not inspect ${ref}; redeploying" >&2
      return 1
    fi
    expected_id_by_ref["${IMAGE_NAMES[$i]}:${tag}"]="$expected_id"
    expected_id_by_ref["$ref"]="$expected_id"
  done
  config_json="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$tag" reconcile_docker "${compose_args[@]}" config --format json)" || model_rc=$?
  (( model_rc == 124 )) && return 124
  if (( model_rc != 0 )); then
    log "same-SHA running-image check could not render the compose model; redeploying" >&2
    return 1
  fi
  model_output="$(SERVICES="$(printf '%s\n' "${non_oneshot[@]}")" python3 -I -c '
import json, os, sys
def replicas(obj):
    if (obj.get("deploy") or {}).get("mode") == "global":
        sys.exit(1)
    scale, dep = obj.get("scale"), (obj.get("deploy") or {}).get("replicas")
    for value in (scale, dep):
        if value is not None and not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
            sys.exit(1)
    if scale is not None and dep is not None and scale != dep:
        sys.exit(1)
    return scale if scale is not None else (dep if dep is not None else 1)
payload = json.load(sys.stdin)
for svc in filter(None, os.environ["SERVICES"].split("\n")):
    obj = payload["services"][svc]
    image = obj.get("image")
    if not isinstance(image, str) or not image:
        sys.exit(1)
    sys.stdout.write(f"{svc}\t{image}\t{replicas(obj)}\n")
' <<<"$config_json")" || parse_rc=$?
  if (( parse_rc != 0 )) || [[ -z "$model_output" ]]; then
    log "same-SHA running-image check could not render the compose model; redeploying" >&2
    return 1
  fi
  while IFS=$'\t' read -r class_svc class_image class_rep; do
    [[ -n "$class_svc" ]] || continue
    rendered_by_svc["$class_svc"]="$class_image"
    desired["$class_svc"]="$class_rep"
  done <<< "$model_output"
  if [[ "${#rendered_by_svc[@]}" -ne "${#non_oneshot[@]}" ]]; then
    log "same-SHA running-image check could not render the compose model; redeploying" >&2
    return 1
  fi
  ps_rc=0
  cids_output="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$tag" reconcile_docker "${compose_args[@]}" ps -a --format '{{.Service}}\t{{.Image}}')" || ps_rc=$?
  (( ps_rc == 124 )) && return 124
  if (( ps_rc != 0 )); then
    log "same-SHA running-image check could not list compose service images; redeploying" >&2
    return 1
  fi
  # ps -a prints one row per container. Every row of a service that must run has
  # to name the rendered reference; orphan and desired=0 services are ignored.
  while IFS=$'\t' read -r ps_svc ps_img; do
    [[ -n "$ps_svc" && -n "$ps_img" ]] || continue
    [[ -n "${rendered_by_svc[$ps_svc]+x}" ]] || continue
    (( desired[$ps_svc] > 0 )) || continue
    seen_in_ps["$ps_svc"]=1
    if [[ "$ps_img" != "${rendered_by_svc[$ps_svc]}" ]]; then
      log "same-SHA service ${ps_svc} live image reference ${ps_img} != rendered ${rendered_by_svc[$ps_svc]}; redeploying" >&2
      return 1
    fi
  done <<< "$cids_output"
  for svc in "${non_oneshot[@]}"; do
    (( desired[$svc] > 0 )) || continue
    if [[ -z "${seen_in_ps[$svc]+x}" ]]; then
      log "same-SHA service ${svc} has no container in compose ps; redeploying" >&2
      return 1
    fi
  done
  for svc in "${non_oneshot[@]}"; do
    rendered="${rendered_by_svc[$svc]}"
    if [[ -n "${expected_id_by_ref[$rendered]+x}" ]]; then
      svc_expected_id="${expected_id_by_ref[$rendered]}"
    else
      # A declared image on another tag/reference is stale, not a sidecar.
      # Strip @digest first; only a trailing :port is a registry port.
      repo_part="${rendered%%@*}"
      [[ "${repo_part##*/}" == *:* ]] && repo_part="${repo_part%:*}"
      stale_ref=0
      for ((i = 0; i < ${#IMAGE_NAMES[@]}; i++)); do
        [[ "$repo_part" == "${IMAGE_NAMES[$i]}" || "$repo_part" == "${IMAGE_REFS[$i]}" ]] && stale_ref=1
      done
      if (( stale_ref == 1 )); then
        log "same-SHA service ${svc} renders stale release image ${rendered} (expected :${tag}); redeploying" >&2
        return 1
      fi
      svc_expected_id=""
      inspect_rc=0
      svc_expected_id="$(reconcile_docker image inspect "$rendered" --format '{{.Id}}')" || inspect_rc=$?
      (( inspect_rc == 124 )) && return 124
      if (( inspect_rc != 0 )) || [[ -z "$svc_expected_id" ]]; then
        log "same-SHA running-image check could not inspect rendered ${rendered} for ${svc}; redeploying" >&2
        return 1
      fi
    fi
    cids_output=""
    ps_rc=0
    cids_output="$(cd "$DEPLOY_DIR" && D3_RELEASE_TAG="$tag" reconcile_docker "${compose_args[@]}" ps -q --status running "$svc")" || ps_rc=$?
    (( ps_rc == 124 )) && return 124
    if (( ps_rc != 0 )); then
      log "same-SHA running-image check could not list running containers for ${svc}; redeploying" >&2
      return 1
    fi
    running_count=0
    while IFS= read -r cid; do
      [[ -n "$cid" ]] && running_count=$((running_count + 1))
    done <<< "$cids_output"
    if [[ "$running_count" -ne "${desired[$svc]}" ]]; then
      log "same-SHA service ${svc} running=${running_count} != desired=${desired[$svc]}; redeploying" >&2
      return 1
    fi
    (( running_count == 0 )) && continue
    while IFS= read -r cid; do
      [[ -n "$cid" ]] || continue
      cid_image_id=""
      inspect_rc=0
      cid_image_id="$(reconcile_docker inspect "$cid" --format '{{.Image}}')" || inspect_rc=$?
      (( inspect_rc == 124 )) && return 124
      if (( inspect_rc != 0 )) || [[ "$cid_image_id" != "$svc_expected_id" ]]; then
        log "same-SHA running image mismatch for ${svc}: expected ${rendered} id=${svc_expected_id}, container ${cid} id=${cid_image_id:-inspect-failed}; redeploying" >&2
        return 1
      fi
    done <<< "$cids_output"
  done
  return 0
}
release_files_skip_forward() {
  [[ "$CURRENT_FILE_STAGE_FAILED" -eq 0 ]] || return 1
  local relpath
  # A tampered compose file must fail here, before it is rendered into the
  # service model the running-image check trusts.
  for relpath in "${FILE_PATHS[@]}"; do
    if ! is_compose_file_path "$relpath"; then
      if ! verify_live_files; then
        log "same-SHA live release files mismatched; skip-forward is forbidden, redeploying"
      else
        log "same-SHA release declares managed config files; skip-forward is forbidden, redeploying"
      fi
      return 1
    fi
  done
  if ! verify_live_files; then
    log "same-SHA live release files mismatched; skip-forward is forbidden, redeploying"
    return 1
  fi
  local match_rc=0
  release_running_images_match || match_rc=$?
  return "$match_rc"
}

release_files_post_probe() { verify_live_files; }
