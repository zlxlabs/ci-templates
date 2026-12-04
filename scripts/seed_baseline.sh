# Sourced under HOST_LOCK by the single-image deploy lane.
seed_baseline_warning() {
  echo "::warning::running-container baseline not seeded: $1" >&2
}

seed_baseline_from_running_container() {
  local service_name container_ids cid oneoff running_image_id entries entry candidate_digest="" matches=0 ref rev seed_tag
  local -a service_cids=()
  local LC_ALL=C

  # Compose service names need not match IMAGE_NAME. Resolve the service that
  # uses the local alias deploy_tag retags, in the same Compose project as up.
  if ! service_name="$(
    cd "$DEPLOY_DIR" && "$DOCKER_BIN" compose config --format json 2>/dev/null | python3 -c '
import json, sys
image, oneshots = sys.argv[1:]
for name, config in json.load(sys.stdin)["services"].items():
    if name not in oneshots.split() and config.get("image") in (image, image + ":latest"):
        print(name)
' "$IMAGE_NAME" "$ONESHOT_SERVICES" 2>/dev/null
  )" || [[ -z "$service_name" || "$service_name" == *$'\n'* ]]; then
    seed_baseline_warning 'could not resolve exactly one Compose service for the deploy image'
    return
  fi
  if ! container_ids="$(cd "$DEPLOY_DIR" && "$DOCKER_BIN" compose ps -q --status running -- "$service_name" 2>/dev/null)"; then
    seed_baseline_warning 'Compose query for running containers failed'
    return
  fi
  # Compose's status filter can include containers started by `compose run`.
  while IFS= read -r cid; do
    [[ -n "$cid" ]] || continue
    if ! oneoff="$("$DOCKER_BIN" inspect --format '{{index .Config.Labels "com.docker.compose.oneoff"}}' "$cid" 2>/dev/null)"; then
      seed_baseline_warning 'could not inspect the Compose oneoff label on a running container'
      return
    fi
    case "$oneoff" in
      True|true) continue ;;
    esac
    service_cids+=("$cid")
  done <<< "$container_ids"
  if (( ${#service_cids[@]} == 0 )) && [[ -n "$container_ids" ]]; then
    seed_baseline_warning 'seeded-baseline-skipped-oneoff: only one-off containers are running for the Compose service'
    return
  fi
  if (( ${#service_cids[@]} != 1 )); then
    seed_baseline_warning 'expected exactly one running container for the Compose service after excluding one-off containers'
    return
  fi
  cid="${service_cids[0]}"
  if ! running_image_id="$("$DOCKER_BIN" inspect --format '{{.Image}}' "$cid" 2>/dev/null)" || [[ -z "$running_image_id" ]]; then
    seed_baseline_warning 'could not inspect the running container image ID'
    return
  fi
  if ! entries="$("$DOCKER_BIN" image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$running_image_id" 2>/dev/null)"; then
    seed_baseline_warning 'could not inspect RepoDigests by running image ID'
    return
  fi
  while IFS= read -r entry; do
    if [[ "${entry%@*}" == "$ACR_IMAGE" && "$entry" == *@sha256:* ]]; then
      candidate_digest="${entry##*@}"
      matches=$((matches + 1))
    fi
  done <<< "$entries"
  if (( matches != 1 )) || [[ ! "$candidate_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    seed_baseline_warning 'expected exactly one valid RepoDigest for the exact ACR repository'
    return
  fi
  ref="$ACR_IMAGE@$candidate_digest"
  if ! "$DOCKER_BIN" pull "$ref" >/dev/null 2>&1; then
    seed_baseline_warning 'ACR digest pull failed'
    return
  fi
  if [[ "$(image_id_for_ref "$ref")" != "$running_image_id" ]]; then
    seed_baseline_warning 'pulled ACR digest image ID differs from running image ID'
    return
  fi

  if ! rev="$("$DOCKER_BIN" image inspect --format '{{ $rev := or (index .Config.Labels "org.opencontainers.image.revision") (index .Config.Labels "GIT_SHA") }}{{ if not $rev }}{{ range .Config.Env }}{{ if and (ge (len .) 8) (eq (slice . 0 8) "GIT_SHA=") }}{{ $rev = slice . 8 }}{{ end }}{{ end }}{{ end }}{{ print $rev }}' "$running_image_id" 2>/dev/null)" ||
     [[ ! "$rev" =~ ^[A-Za-z0-9._-]{1,121}$ ]]; then
    rev=unknown
  fi
  seed_tag="pre-d3-$rev"
  [[ "$seed_tag" != "$GIT_SHA" ]] || seed_tag=pre-d3-unknown
  if [[ "$seed_tag" == "$GIT_SHA" ]]; then
    seed_baseline_warning 'synthetic tag would equal the deploy tag'
    return
  fi

  # Readers coordinating on HOST_LOCK cannot observe a half pair. Publish the
  # digest first: interruption before the tag must never enable tag-only rollback.
  if ! (
    tag_tmp="" digest_tmp="" publishing=0
    trap 'rm -f -- "$tag_tmp" "$digest_tmp"; if (( publishing )); then rm -f -- "$GOOD_DIGEST_FILE" "$GOOD_TAG_FILE"; fi' EXIT
    trap 'exit 1' HUP INT TERM
    tag_tmp="$(mktemp "${GOOD_TAG_FILE}.tmp.XXXXXX")" &&
      digest_tmp="$(mktemp "${GOOD_DIGEST_FILE}.tmp.XXXXXX")" &&
      printf '%s\n' "$seed_tag" > "$tag_tmp" &&
      printf '%s\n' "$candidate_digest" > "$digest_tmp" || exit 1
    publishing=1
    mv -T -- "$digest_tmp" "$GOOD_DIGEST_FILE" && mv -T -- "$tag_tmp" "$GOOD_TAG_FILE" || exit 1
    trap - EXIT
  ); then
    seed_baseline_warning 'could not publish the baseline file pair'
    return
  fi
  prev_good="$seed_tag"
  prev_good_digest="$candidate_digest"
  log "seeded baseline from running container tag=$seed_tag digest=$candidate_digest"
}

# Tag and digest commit together (#113 F3). A failed redirect may already have
# truncated the digest, so both anchors are copied back; a failed copy is not swallowed.
_last_good_copy() { [ ! -f "$1" ] || cp -- "$1" "$2"; }
_last_good_restore() {
  local restore_rc=0 src
  for src in last_good_tag last_good_digest; do
    [ -f "$1/$src" ] || continue
    ( set +e; rm -rf -- "$2/$src" && cp -- "$1/$src" "$2/$src" ) || restore_rc=1
  done
  [ "$restore_rc" -eq 0 ] || echo "::error::LAST-GOOD-RESTORE-FAILED: tag and digest were not restored together" >&2
  return "$restore_rc"
}
promote_last_good() {
  local tag="$1" ref="$2" digest="" backup=""
  digest="$(image_digest_for_ref "$ref")"; backup="$(mktemp -d "${STATE_DIR}/.last-good-prev.XXXXXX")" || return 1
  _last_good_copy "$GOOD_TAG_FILE" "$backup/last_good_tag" || { rm -rf -- "$backup"; return 1; }
  _last_good_copy "$GOOD_DIGEST_FILE" "$backup/last_good_digest" || { rm -rf -- "$backup"; return 1; }
  if ! { printf '%s\n' "$tag" > "$GOOD_TAG_FILE" && printf '%s\n' "$digest" > "$GOOD_DIGEST_FILE"; }; then
    _last_good_restore "$backup" "$STATE_DIR" || { rm -rf -- "$backup"; return 1; }
    rm -rf -- "$backup"; return 1
  fi
  rm -rf -- "$backup"
  IMAGE_DIGEST="$digest"; IMAGE_ID="$(image_id_for_ref "$ref")"
  [ -z "$digest" ] && { log "last good digest unavailable for ${ref}; recorded an empty digest and will fall back to tag on rollback"; return 0; }
  log "recorded last good digest ${digest}"
}
