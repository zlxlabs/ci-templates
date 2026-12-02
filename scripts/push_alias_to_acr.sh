#!/usr/bin/env bash
# Publish a second immutable tag for an already-built image without rebuilding.
set -euo pipefail

: "${SOURCE_IMAGE:?SOURCE_IMAGE required}"
: "${TARGET_IMAGE:?TARGET_IMAGE required}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
TIMEOUT_BIN="${TIMEOUT_BIN:-timeout}"
PUSH_TIMEOUT_SECONDS="${PUSH_TIMEOUT_SECONDS:-300}"
PUSH_TIMEOUT_KILL_AFTER_SECONDS="${PUSH_TIMEOUT_KILL_AFTER_SECONDS:-15}"
PUSH_MAX_ATTEMPTS="${PUSH_MAX_ATTEMPTS:-3}"
PUSH_RETRY_DELAY_SECONDS="${PUSH_RETRY_DELAY_SECONDS:-10}"

is_pos() { [[ "$1" =~ ^[1-9][0-9]*$ ]]; }
is_nonneg() { [[ "$1" =~ ^[0-9]+$ ]]; }
is_pos "$PUSH_TIMEOUT_SECONDS" && [ "$PUSH_TIMEOUT_SECONDS" -le 300 ] || {
  echo "PUSH_TIMEOUT_SECONDS must be 1..300" >&2; exit 2;
}
is_pos "$PUSH_TIMEOUT_KILL_AFTER_SECONDS" && [ "$PUSH_TIMEOUT_KILL_AFTER_SECONDS" -le 15 ] || {
  echo "PUSH_TIMEOUT_KILL_AFTER_SECONDS must be 1..15" >&2; exit 2;
}
is_pos "$PUSH_MAX_ATTEMPTS" && [ "$PUSH_MAX_ATTEMPTS" -le 3 ] || {
  echo "PUSH_MAX_ATTEMPTS must be 1..3" >&2; exit 2;
}
is_nonneg "$PUSH_RETRY_DELAY_SECONDS" || { echo "PUSH_RETRY_DELAY_SECONDS must be >=0" >&2; exit 2; }

if [[ "${VERIFY_IMMUTABLE_TARGET:-}" == 1 ]]; then
  source_id="$("$DOCKER_BIN" image inspect --format '{{.Id}}' "$SOURCE_IMAGE")" || exit 1
  [[ -n "$source_id" ]] || { echo "::error::alias-source-id-missing: ${SOURCE_IMAGE}" >&2; exit 1; }

  if probe_output="$("$DOCKER_BIN" manifest inspect "$TARGET_IMAGE" 2>&1)"; then
    "$DOCKER_BIN" pull "$TARGET_IMAGE" || exit 1
    target_id="$("$DOCKER_BIN" image inspect --format '{{.Id}}' "$TARGET_IMAGE")" || exit 1
    if [[ "$target_id" != "$source_id" ]]; then
      echo "::error::alias-target-immutable-mismatch: ${TARGET_IMAGE} already identifies a different image" >&2
      exit 1
    fi
    exit 0
  fi

  # Only a single, explicit missing-manifest/repository diagnostic permits a push.
  # In particular, "not found" inside an auth or network error is not evidence.
  if [[ "$probe_output" == *$'\n'* ]] || ! [[
    "$probe_output" == "no such manifest: $TARGET_IMAGE" ||
    "$probe_output" == "manifest unknown" || "$probe_output" == 'manifest unknown: '* ||
    "$probe_output" == "name unknown" || "$probe_output" == 'name unknown: '* ||
    "$probe_output" == "not found" || "$probe_output" == "$TARGET_IMAGE: not found"
  ]]; then
    echo "::error::alias-target-probe-failed: could not establish whether ${TARGET_IMAGE} exists" >&2
    exit 1
  fi
  "$DOCKER_BIN" tag "$source_id" "$TARGET_IMAGE"
fi

attempt=1
while :; do
  echo "[alias-push] ${TARGET_IMAGE} (attempt ${attempt}/${PUSH_MAX_ATTEMPTS})"
  rc=0
  "$TIMEOUT_BIN" --kill-after="${PUSH_TIMEOUT_KILL_AFTER_SECONDS}s" \
    "${PUSH_TIMEOUT_SECONDS}s" "$DOCKER_BIN" push "$TARGET_IMAGE" || rc=$?
  if [ "$rc" -eq 0 ]; then exit 0; fi
  if [ "$attempt" -ge "$PUSH_MAX_ATTEMPTS" ]; then
    echo "alias push ${TARGET_IMAGE} failed after ${PUSH_MAX_ATTEMPTS} attempts" >&2
    exit 1
  fi
  attempt=$((attempt + 1))
  sleep "$PUSH_RETRY_DELAY_SECONDS"
done
