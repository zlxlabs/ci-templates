#!/bin/bash
# Build + push to ACR with an IMMUTABLE git-SHA tag (build-deploy.yml internals).
#
# Hardened over the docker-package skill's push_to_acr.sh: the image is tagged
# with the git SHA so deploys and rollbacks pin an exact, immutable artifact.
set -euo pipefail

if [[ -n "${BUILD_ARGS_FILE:-}" && ! -f "$BUILD_ARGS_FILE" ]]; then
  echo "::error::missing-build-args-file: BUILD_ARGS_FILE must point to a regular file" >&2
  exit 1
fi

: "${ACR_REGISTRY:?ACR_REGISTRY required}"
: "${ACR_NAMESPACE:?ACR_NAMESPACE required}"
: "${IMAGE_NAME:?IMAGE_NAME required}"
: "${GIT_SHA:?GIT_SHA required}"

BUILD_CONTEXT="${BUILD_CONTEXT:-.}"
DOCKERFILE="${DOCKERFILE:-Dockerfile}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
ACR_IMAGE="${ACR_REGISTRY}/${ACR_NAMESPACE}/${IMAGE_NAME}"
PUSH_TIMEOUT_SECONDS="${PUSH_TIMEOUT_SECONDS:-300}"
PUSH_TIMEOUT_KILL_AFTER_SECONDS="${PUSH_TIMEOUT_KILL_AFTER_SECONDS:-15}"
PUSH_MAX_ATTEMPTS="${PUSH_MAX_ATTEMPTS:-3}"
PUSH_RETRY_DELAY_SECONDS="${PUSH_RETRY_DELAY_SECONDS:-10}"

# opt-in 本地网络 registry 镜像(host:port,如 tailnet MagicDNS 名):部署关键路径。
# 留空(默认)= 禁用本地 registry,只推送 ACR。
LOCAL_REGISTRY="${LOCAL_REGISTRY:-}"
BUILDER_NAME="ci-templates-registry-cache"

is_positive_integer() {
  [[ "$1" =~ ^[1-9][0-9]*$ ]]
}

is_non_negative_integer() {
  [[ "$1" =~ ^[0-9]+$ ]]
}

if ! is_positive_integer "$PUSH_TIMEOUT_SECONDS"; then
  echo "PUSH_TIMEOUT_SECONDS must be a positive integer, got: $PUSH_TIMEOUT_SECONDS" >&2
  exit 2
fi
if [ "$PUSH_TIMEOUT_SECONDS" -gt 300 ]; then
  echo "PUSH_TIMEOUT_SECONDS must not exceed 300, got: $PUSH_TIMEOUT_SECONDS" >&2
  exit 2
fi
if ! is_positive_integer "$PUSH_TIMEOUT_KILL_AFTER_SECONDS"; then
  echo "PUSH_TIMEOUT_KILL_AFTER_SECONDS must be a positive integer, got: $PUSH_TIMEOUT_KILL_AFTER_SECONDS" >&2
  exit 2
fi
if [ "$PUSH_TIMEOUT_KILL_AFTER_SECONDS" -gt 15 ]; then
  echo "PUSH_TIMEOUT_KILL_AFTER_SECONDS must not exceed 15, got: $PUSH_TIMEOUT_KILL_AFTER_SECONDS" >&2
  exit 2
fi
if ! is_positive_integer "$PUSH_MAX_ATTEMPTS"; then
  echo "PUSH_MAX_ATTEMPTS must be a positive integer, got: $PUSH_MAX_ATTEMPTS" >&2
  exit 2
fi
if [ "$PUSH_MAX_ATTEMPTS" -gt 3 ]; then
  echo "PUSH_MAX_ATTEMPTS must not exceed 3, got: $PUSH_MAX_ATTEMPTS" >&2
  exit 2
fi
if ! is_non_negative_integer "$PUSH_RETRY_DELAY_SECONDS"; then
  echo "PUSH_RETRY_DELAY_SECONDS must be a non-negative integer, got: $PUSH_RETRY_DELAY_SECONDS" >&2
  exit 2
fi

# 校验 LOCAL_REGISTRY 的形状:只接受 host[:port],拒绝协议前缀(http://)、凭据
# (user:pass@host)、多余路径(host:port/extra)——这些一旦混进下面的
# ${LOCAL_REGISTRY}/${ACR_NAMESPACE}/${IMAGE_NAME} 镜像引用,凭据会连同 docker
# tag/push 命令行和 warning 文本一起被打进构建日志,发生泄漏。错误信息里绝不
# 回显原值,只说期望格式,否则校验本身就成了泄漏点。
#
# 首尾字符必须是字母/数字(OCR round-2 finding #7/#4,high):不锚定首字符的话,
# "--evil-flag" 这类值能通过 `[A-Za-z0-9.-]+`,拼进 docker tag/push 的镜像引用后,
# 会被 docker CLI 当成一个以 "-" 开头的参数解析成 flag,而不是镜像名——是真实的
# CLI flag 注入面。与 scripts/pull_and_deploy.sh 里同一个正则同步修。
is_valid_registry_host() {
  [[ "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]+)?$ ]]
}

if [ -n "$LOCAL_REGISTRY" ] && ! is_valid_registry_host "$LOCAL_REGISTRY"; then
  echo "::error::local_registry has an invalid shape — expected host[:port] only (no scheme prefix like http://, no credentials, no path)" >&2
  exit 2
fi

# One bounded push attempt that cleans up the WHOLE process tree on deadline.
# Deliberately not timeout(1): signalling the child's process group is an
# implementation detail that diverges between coreutils implementations.
# GNU coreutils kills the whole group, but the uutils default on ubuntu 26.04
# runners only kills the direct child — a client that ignores TERM left its
# grandchildren alive, holding the Actions log pipe until they exited on
# their own (measured on ubuntu:26.04 / uutils 0.10.0: a `sleep 10`
# grandchild kept the pipe open for 10.0s; GNU coreutils 9.4 closes it in
# 2.0s). So the client runs in its own process group (setsid, util-linux;
# the async child is never a process-group leader, so setsid does not fork
# and $! stays the real pid) and this script TERMs, then KILLs, that group
# itself. Exit codes keep the timeout(1) contract: 124 = deadline hit and
# TERM sufficed, 137 = KILL was required, anything else = docker's own exit
# status. Polling at 0.2s keeps deadlines exact to within one tick.
push_once() (
  local tag="$1" p polls max rc
  setsid "$DOCKER_BIN" push "$tag" &
  p=$!
  polls=0
  max=$((PUSH_TIMEOUT_SECONDS * 5))
  while kill -0 "$p" 2>/dev/null && [ "$polls" -lt "$max" ]; do
    sleep 0.2
    polls=$((polls + 1))
  done
  if ! kill -0 "$p" 2>/dev/null; then
    wait "$p" && rc=0 || rc=$?
    return "$rc"
  fi
  kill -TERM -- "-$p" 2>/dev/null || true
  polls=0
  max=$((PUSH_TIMEOUT_KILL_AFTER_SECONDS * 5))
  while kill -0 "$p" 2>/dev/null && [ "$polls" -lt "$max" ]; do
    sleep 0.2
    polls=$((polls + 1))
  done
  if kill -0 "$p" 2>/dev/null; then
    rc=137
  else
    rc=124
  fi
  # Sweep the group even when the client already died from TERM: a stuck
  # grandchild would otherwise outlive the attempt, still holding the log
  # pipe (GNU timeout leaks the same way — it stops once its direct child
  # is gone, without ever sending KILL to the group).
  kill -KILL -- "-$p" 2>/dev/null || true
  wait "$p" 2>/dev/null || true
  return "$rc"
)

# An immutable SHA push is safe to retry: it always points to the same image
# bytes. Bound every attempt so a stalled blob upload cannot keep a deployment
# job silent for tens of minutes. Do not publish a mutable registry `latest`:
# the deploy host retags the verified SHA locally for compose compatibility.
push_with_retry() {
  local tag="$1"
  local max_attempts="$2"
  local attempt=1 rc=0

  while true; do
    echo "[push] pushing ${tag} (attempt ${attempt}/${max_attempts}, timeout ${PUSH_TIMEOUT_SECONDS}s)"
    if push_once "$tag"; then
      return 0
    else
      rc=$?
    fi

    if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
      echo "::warning::push ${tag} timed out after ${PUSH_TIMEOUT_SECONDS}s"
    else
      echo "::warning::push ${tag} failed (rc=${rc})"
    fi

    if [ "$attempt" -ge "$max_attempts" ]; then
      echo "::error::push ${tag} failed after ${max_attempts} attempts"
      return 1
    fi

    attempt=$((attempt + 1))
    echo "[push] retrying ${tag} in ${PUSH_RETRY_DELAY_SECONDS}s"
    sleep "$PUSH_RETRY_DELAY_SECONDS"
  done
}

print_toolchain_fingerprint() {
  local version_info docker_client=unknown docker_server=unknown buildx_version=unknown storage_driver=unknown

  if version_info="$("$DOCKER_BIN" version --format 'client={{.Client.Version}} server={{.Server.Version}}' 2>/dev/null)" \
    && [[ "$version_info" == client=*' server='* ]]; then
    docker_client="${version_info#client=}"
    docker_server="${docker_client#* server=}"
    docker_client="${docker_client%% server=*}"
    [ -n "$docker_client" ] || docker_client=unknown
    [ -n "$docker_server" ] || docker_server=unknown
  fi
  if buildx_version="$("$DOCKER_BIN" buildx version 2>/dev/null)" && [ -n "$buildx_version" ]; then
    :
  else
    buildx_version=unknown
  fi
  if storage_driver="$("$DOCKER_BIN" info --format '{{.Driver}}' 2>/dev/null)" && [ -n "$storage_driver" ]; then
    :
  else
    storage_driver=unknown
  fi

  echo "[push] toolchain: docker_client=${docker_client} docker_server=${docker_server} buildx=${buildx_version} storage_driver=${storage_driver}" >&2
}

# docker manifest inspect exits non-zero both for an absent tag and for registry
# failures. Only Docker's explicit not-found response means safe-to-build.
probe_acr_sha() {
  local ref="$1" output rc
  if output="$("$DOCKER_BIN" manifest inspect "$ref" 2>&1)"; then
    return 0
  else
    rc=$?
  fi

  if [[ "$output" == *"no such manifest: ${ref}"* ]]; then
    return 1
  fi

  echo "::error::ACR-SHA-PROBE-FAILED ${ref} (docker manifest inspect rc=${rc})"
  return 2
}

extra_build_options=()
BUILD_ARGS_SHA256=""
if [[ -n "${BUILD_ARGS_FILE:-}" ]]; then
  BUILD_ARGS_SHA256="$(sha256sum < "$BUILD_ARGS_FILE")"
  BUILD_ARGS_SHA256="${BUILD_ARGS_SHA256%% *}"
  while IFS= read -r line || [[ -n "$line" ]]; do
    extra_build_options+=(--build-arg "$line")
  done < "$BUILD_ARGS_FILE"
  extra_build_options+=(--label "io.zlxlabs.build_args_sha256=${BUILD_ARGS_SHA256}")
fi

cache_build_args=()
for name in PIP_INDEX_URL PIP_TRUSTED_HOST; do
  if [[ -n "${!name:-}" ]]; then
    cache_build_args+=(--build-arg "${name}=${!name}")
  fi
done

# Backups for uv.lock files rewritten only for the duration of this process.
# Empty means nothing was touched. The EXIT trap restores them byte-for-byte.
uv_lock_backup_dir=""

restore_rewritten_uv_locks() {
  local dir="${uv_lock_backup_dir:-}"
  [[ -n "$dir" && -d "$dir" ]] || return 0
  local i=0 path
  while [[ -f "$dir/$i.path" && -f "$dir/$i.orig" ]]; do
    path="$(<"$dir/$i.path")"
    if ! cp -a -- "$dir/$i.orig" "$path"; then
      echo "::error::failed to restore uv.lock: ${path} (backup remains at ${dir})" >&2
      return 1
    fi
    i=$((i + 1))
  done
  rm -rf -- "$dir"
  uv_lock_backup_dir=""
}

# Point locked PyPI artifact URLs at the LAN cache for this build only.
# uv.lock stores https://files.pythonhosted.org/packages/<hash>/<file>. The cache
# serves that same path at <cache_base>/packages/<hash>/<file> (nginx
# `location /packages/` proxies to files.pythonhosted.org/packages/). Replacing
# the host with <cache_base>/packages/ would request /packages/packages/ and 404.
# cache_base is PIP_INDEX_URL with a trailing /simple or /simple/ removed.
# A non-simple index is left alone with a warning. No uv.lock, or an unwritable
# one, is not an error. .git is not scanned. EXIT restores the original bytes.
rewrite_uv_locks_for_pypi_cache() {
  local index="${PIP_INDEX_URL:-}"
  [[ -n "$index" ]] || return 0

  local base=""
  case "$index" in
    */simple/) base="${index%/simple/}" ;;
    */simple) base="${index%/simple}" ;;
    *)
      echo "::warning::PIP_INDEX_URL does not end with /simple or /simple/; skipping uv.lock cache rewrite" >&2
      return 0
      ;;
  esac
  base="${base%/}"
  local packages_prefix="${base}/packages/"

  local -a locks=()
  local path
  while IFS= read -r -d '' path; do
    locks+=("$path")
  done < <(find "$BUILD_CONTEXT" -name .git -type d -prune -o -type f -name uv.lock -print0 | sort -z)

  local -a writable=()
  if [[ ${#locks[@]} -gt 0 ]]; then
    for path in "${locks[@]}"; do
      if [[ -w "$path" ]]; then
        writable+=("$path")
      else
        echo "::warning::uv.lock is not writable; skipping cache rewrite: ${path}" >&2
      fi
    done
  fi
  [[ ${#writable[@]} -gt 0 ]] || return 0

  uv_lock_backup_dir="$(mktemp -d "${TMPDIR:-/tmp}/push-to-acr-uvlock.XXXXXX")"
  trap restore_rewritten_uv_locks EXIT

  local i=0
  for path in "${writable[@]}"; do
    cp -a -- "$path" "$uv_lock_backup_dir/$i.orig"
    printf '%s\n' "$path" > "$uv_lock_backup_dir/$i.path"
    i=$((i + 1))
  done

  for path in "${writable[@]}"; do
    UV_LOCK_PATH="$path" PACKAGES_PREFIX="$packages_prefix" python3 -I -c '
import os
import pathlib
path = pathlib.Path(os.environ["UV_LOCK_PATH"])
old = b"https://files.pythonhosted.org/packages/"
prefix = os.environ["PACKAGES_PREFIX"].encode()
path.write_bytes(path.read_bytes().replace(old, prefix))
'
  done
  echo "[push] rewriting ${#writable[@]} uv.lock file(s) to the PyPI cache for this image build"
}

build_classic_docker_image() {
  "$DOCKER_BIN" build \
    --provenance=false \
    --sbom=false \
    --build-arg "GIT_SHA=${GIT_SHA}" "${cache_build_args[@]}" "${extra_build_options[@]}" \
    -f "${BUILD_CONTEXT}/${DOCKERFILE}" \
    -t "${ACR_IMAGE}:${GIT_SHA}" \
    "${BUILD_CONTEXT}"
}

# Render only validated URL authorities, never raw daemon output. Keep the
# daemon's priority order; BuildKit can use only one protocol per authority.
read_buildkit_mirror_config() {
  "$DOCKER_BIN" info --format '{{range .RegistryConfig.Mirrors}}{{.}}{{"\n"}}{{end}}' 2>/dev/null | python3 -I -c '
import ipaddress
import re
import sys

label = rb"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
pattern = rb"(https?)://(" + label + rb"(?:\." + label + rb")*\.?|\[[0-9a-fA-F:.]+\])"
url = re.compile(pattern + rb"(?::([0-9]{1,5}))?/?")
mirrors = {}
for line in sys.stdin.buffer:
    match = url.fullmatch(line.rstrip(b"\n"))
    if not match:
        continue
    scheme, host, port = match.groups()
    if host.startswith(b"["):
        try:
            host = f"[{ipaddress.IPv6Address(host[1:-1].decode())}]".encode()
        except ValueError:
            continue
    if port and not 0 < int(port) <= 65535:
        continue
    authority = host.decode().lower() + (f":{int(port)}" if port else "")
    mirrors.setdefault(authority, scheme.decode())

if mirrors:
    for host, scheme in {"docker.io": None, **mirrors}.items():
        print(f"[registry.\"{host}\"]")
        if host == "docker.io":
            print("mirrors = [" + ", ".join(f"\"{entry}\"" for entry in mirrors) + "]")
        if scheme is not None:
            print("http = " + ("true" if scheme == "http" else "false"))
        print()
'
}

# Registry cache build. Only builder creation failure falls back to classic
# docker build. A failing `buildx build` is the real build error and must fail
# this script; a silent classic rebuild hides it and burns another full build.
build_registry_cached_image() (
  local cache_ref="${LOCAL_REGISTRY}/${ACR_NAMESPACE}/${IMAGE_NAME}:buildcache"
  local mirror_config builder_info fingerprint config="" create_rc=0
  local -a create_opts=()
  local recreate=0

  if ! mirror_config="$(read_buildkit_mirror_config)"; then
    echo "::error::failed to read Docker daemon registry mirrors" >&2
    return 1
  fi
  if [[ -n "$mirror_config" ]]; then
    fingerprint="$(printf '%s\n' "$mirror_config" | sha256sum)"
    fingerprint="${fingerprint%% *}"
  fi
  if builder_info="$("$DOCKER_BIN" buildx inspect "$BUILDER_NAME" 2>/dev/null)"; then
    if [[ -n "$mirror_config" ]] && ! grep -Eq \
        "^Driver Options:.*[[:blank:]]env\.CI_TEMPLATES_MIRRORS_SHA256=\"${fingerprint}\"([[:blank:]]|$)" <<< "$builder_info"; then
      "$DOCKER_BIN" buildx rm --keep-state "$BUILDER_NAME"
      recreate=1
    fi
  else
    recreate=1
  fi
  if [[ "$recreate" == 1 ]]; then
    if [[ -n "$mirror_config" ]]; then
      config="$(mktemp "${TMPDIR:-/tmp}/push-to-acr-buildkitd.XXXXXX.toml")"
      # This subshell owns only the TOML; the parent EXIT trap owns uv.lock.
      trap 'rm -f -- "$config"' EXIT
      printf '%s\n' "$mirror_config" > "$config"
      create_opts+=(--config "$config" --driver-opt "env.CI_TEMPLATES_MIRRORS_SHA256=${fingerprint}")
    fi
    "$DOCKER_BIN" buildx create --name "$BUILDER_NAME" --driver docker-container --bootstrap \
      "${create_opts[@]}" >/dev/null 2>&1 || create_rc=$?
    if [[ -n "$config" ]]; then
      rm -f -- "$config"
      trap - EXIT
    fi
    if [[ "$create_rc" != 0 ]]; then
      echo "::warning::buildx builder initialization failed; falling back to classic docker build"
      build_classic_docker_image
      return
    fi
  fi

  "$DOCKER_BIN" buildx build \
    --builder "$BUILDER_NAME" \
    --provenance=false \
    --sbom=false \
    --build-arg "GIT_SHA=${GIT_SHA}" "${cache_build_args[@]}" "${extra_build_options[@]}" \
    -f "${BUILD_CONTEXT}/${DOCKERFILE}" \
    -t "${ACR_IMAGE}:${GIT_SHA}" \
    --cache-from "type=registry,ref=${cache_ref}" \
    --cache-to "type=registry,ref=${cache_ref},mode=max,ignore-error=true" \
    --load \
    "${BUILD_CONTEXT}"
)

print_toolchain_fingerprint
sha_ref="${ACR_IMAGE}:${GIT_SHA}"
sha_exists=0
if probe_acr_sha "$sha_ref"; then
  sha_exists=1
  if [[ -z "${BUILD_ARGS_FILE:-}" && "${VERIFY_BUILD_ARGS_LABEL:-}" != 1 ]]; then
    echo "[push] ACR tag already exists → reuse: ${sha_ref}"
  fi
  "$DOCKER_BIN" pull "$sha_ref"
  if [[ -n "${BUILD_ARGS_FILE:-}" || "${VERIFY_BUILD_ARGS_LABEL:-}" == 1 ]]; then
    actual_label="$("$DOCKER_BIN" image inspect --format '{{index .Config.Labels "io.zlxlabs.build_args_sha256"}}' "$sha_ref")"
    if [[ "$actual_label" != "$BUILD_ARGS_SHA256" ]]; then
      echo "::error::build-args-sha-mismatch: immutable tag ${sha_ref} has different or unverified build arguments; rebuild with a new commit" >&2
      exit 1
    fi
    echo "[push] ACR tag and build arguments match → reuse: ${sha_ref}"
  fi
else
  probe_rc=$?
  if [ "$probe_rc" -ne 1 ]; then
    exit 1
  fi
  echo "[push] building ${sha_ref}"
  rewrite_uv_locks_for_pypi_cache
  if [ -n "$LOCAL_REGISTRY" ]; then
    build_registry_cached_image
  else
    build_classic_docker_image
  fi
fi

# 本地 registry 是可选的拉取加速路径；ACR SHA tag 是必须的归档，推送失败始终致命。
local_enabled=0
local_ok=0
if [ -n "$LOCAL_REGISTRY" ]; then
  local_enabled=1
  LOCAL_IMAGE="${LOCAL_REGISTRY}/${ACR_NAMESPACE}/${IMAGE_NAME}"
  if "$DOCKER_BIN" tag "${ACR_IMAGE}:${GIT_SHA}" "${LOCAL_IMAGE}:${GIT_SHA}"; then
    if push_with_retry "${LOCAL_IMAGE}:${GIT_SHA}" "$PUSH_MAX_ATTEMPTS"; then
      local_ok=1
    else
      echo "::warning::local registry push failed for ${LOCAL_IMAGE}:${GIT_SHA} — this deploy will fall back to ACR-only for this SHA"
    fi
  else
    echo "::warning::local retag to ${LOCAL_IMAGE}:${GIT_SHA} failed — skipping local registry push, falling back to ACR-only for this SHA"
  fi
fi

acr_ok=1
if [ "$sha_exists" -eq 0 ]; then
  acr_ok=0
  if push_with_retry "${ACR_IMAGE}:${GIT_SHA}" "$PUSH_MAX_ATTEMPTS"; then
    acr_ok=1
  fi
fi

if [ "$acr_ok" -ne 1 ]; then
  echo "::error::push failed for ${GIT_SHA} to every configured registry — image not available anywhere"
  exit 1
fi

if [ "$local_enabled" -eq 1 ]; then
  echo "[push] done: ${ACR_IMAGE}:${GIT_SHA} (local registry $([ "$local_ok" -eq 1 ] && echo ok || echo failed), ACR $([ "$acr_ok" -eq 1 ] && echo ok || echo failed))"
else
  echo "[push] done: ${ACR_IMAGE}:${GIT_SHA}"
fi
