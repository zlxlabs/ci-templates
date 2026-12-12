#!/bin/bash
# SSH-side deploy internals for the ci-templates reusable workflow (T4).
#
# Hardened over the docker-package skill's original pull_and_deploy.sh:
#   - per-host flock      : concurrent deploys to the same host serialize
#   - immutable SHA tag   : deploys ${ACR_IMAGE}:${GIT_SHA}, never :latest
#   - last-good tracking  : records the last healthy tag for rollback
#   - health probe gate   : warmup + retries + expected status
#   - auto rollback       : probe or deploy_tag failure -> redeploy previous good tag
#   - busy-lock gate      : opt-in (BUSY_LOCK_FILE); exit codes: 0=healthy
#                           (probe + image reconcile passed), 1=probe failed
#                           (rolled back), 3=deferred (service busy, busy lock
#                           not acquired in time, old container untouched),
#                           5=deploy healthy but image reconcile failed
#                           (last_good already promoted; no auto-rollback)
#   - deferred intent     : opt-in (INTENT_FILE_ENABLED=true); on exit 3,
#                           persist latest deploy intent under ~/.d3-converge
#
# All inputs come from the environment so the build-deploy.yml job can export
# them and so tests can inject mocks (DOCKER_BIN / CURL_BIN).
set -euo pipefail

# --- required inputs ---------------------------------------------------------
: "${IMAGE_NAME:?IMAGE_NAME required}"     # local tag, e.g. ops-dispatcher
: "${ACR_IMAGE:?ACR_IMAGE required}"       # full registry path
: "${GIT_SHA:?GIT_SHA required}"           # immutable image tag to deploy
: "${DEPLOY_DIR:?DEPLOY_DIR required}"     # project root holding the compose file

# --- tunables (sane defaults) ------------------------------------------------
STATE_DIR="${STATE_DIR:-${DEPLOY_DIR}/.deploy-state}"
HOST_LOCK="${HOST_LOCK:-/var/lock/fleet-deploy.lock}"   # ONE lock per host
DOCKER_BIN="${DOCKER_BIN:-docker}"
CURL_BIN="${CURL_BIN:-curl}"

BUSY_LOCK_FILE="${BUSY_LOCK_FILE:-}"        # opt-in deploy gate; empty = off
BUSY_LOCK_TIMEOUT="${BUSY_LOCK_TIMEOUT:-600}"
INTENT_FILE_ENABLED="${INTENT_FILE_ENABLED:-}"  # opt-in deferred intent; true = on

PULL_RETRIES="${PULL_RETRIES:-6}"
PULL_RETRY_DELAY="${PULL_RETRY_DELAY:-10}"  # base seconds; backoff = delay * attempt

# opt-in 本地网络 registry 镜像全路径(如 host:port/namespace/image);留空(默认)=
# 禁用,pull_image() 退化为改动前的纯 ACR 单路径,行为逐字节不变。不是 caller 可传
# 的 workflow input——由 build-deploy.yml 的 deploy 步骤按 LOCAL_REGISTRY(若非空)
# 现场拼出,与 ACR_IMAGE 的组装方式完全对称。
LOCAL_IMAGE="${LOCAL_IMAGE:-}"
LOCAL_PULL_RETRIES="${LOCAL_PULL_RETRIES:-2}"
LOCAL_PULL_RETRY_DELAY="${LOCAL_PULL_RETRY_DELAY:-1}"  # base seconds; backoff = delay * attempt

HEALTHCHECK_URL="${HEALTHCHECK_URL:-}"
HEALTHCHECK_EXPECT_STATUS="${HEALTHCHECK_EXPECT_STATUS:-200}"
HEALTHCHECK_RETRIES="${HEALTHCHECK_RETRIES:-5}"
HEALTHCHECK_INTERVAL="${HEALTHCHECK_INTERVAL:-3}"   # seconds between probes
HEALTHCHECK_WARMUP="${HEALTHCHECK_WARMUP:-5}"       # seconds before first probe
HEALTHCHECK_TIMEOUT="${HEALTHCHECK_TIMEOUT:-5}"     # per-probe curl timeout
EVIDENCE_TIMEOUT="${EVIDENCE_TIMEOUT:-20}"           # per-evidence-command timeout
RECONCILE_CMD_TIMEOUT="${RECONCILE_CMD_TIMEOUT:-60}" # per docker/compose call during reconcile
ONESHOT_SERVICES="${ONESHOT_SERVICES:-}"
ROLLBACK_MODE=0

# optional test/observability hooks
DEPLOY_EVENT_LOG="${DEPLOY_EVENT_LOG:-}"
DEPLOY_ID="${DEPLOY_ID:-$$}"

GOOD_TAG_FILE="${STATE_DIR}/last_good_tag"
GOOD_DIGEST_FILE="${STATE_DIR}/last_good_digest"
RESULT_FILE="${STATE_DIR}/last_deploy_result.json"

DEPLOY_OUTCOME=""
IMAGE_ID=""
IMAGE_DIGEST=""
# 本地 registry 回退可见性(issue #87):本次回执描述的镜像,最近一次 pull_image()
# 实际从哪条链路拿到——local=本地拉取并 retag 成功;acr=未走本地路径(未配
# LOCAL_IMAGE / ref 带 digest);acr-fallback=配了本地但拉取失败改走 ACR。发生
# 回滚时回执描述的是回滚镜像,故取回滚那一次 pull 的来源。
IMAGE_SOURCE="acr"
PROBE_STATUS="skipped"
PROBE_FINAL_CODE=""
PROBE_ATTEMPTS=0
PROBE_ELAPSED_S=0

log()   { echo "[deploy] $*"; }
event() { [ -n "$DEPLOY_EVENT_LOG" ] && echo "$1:${DEPLOY_ID}" >> "$DEPLOY_EVENT_LOG" || true; }

image_digest_for_ref() {
  local ref="$1" raw=""
  if ! raw="$("$DOCKER_BIN" image inspect --format '{{index .RepoDigests 0}}' "$ref" 2>/dev/null)"; then
    raw=""
  fi
  [ -n "$raw" ] || return 0
  # A local-registry retag may expose a local RepoDigests entry. It is not an
  # offsite rollback anchor, so deliberately record an empty digest instead.
  if [ -n "$LOCAL_IMAGE" ] && [[ "$raw" == "${LOCAL_IMAGE}"@* ]]; then
    return 0
  fi
  case "$raw" in
    sha256:*) printf '%s\n' "$raw" ;;
    *@sha256:*) printf '%s\n' "${raw##*@}" ;;
  esac
}

image_id_for_ref() {
  local ref="$1" image_id=""
  if ! image_id="$("$DOCKER_BIN" image inspect --format '{{.Id}}' "$ref" 2>/dev/null)"; then
    image_id=""
  fi
  printf '%s\n' "$image_id"
}

record_last_good_identity() {
  local ref="$1" digest=""
  digest="$(image_digest_for_ref "$ref")"
  printf '%s\n' "$digest" > "$GOOD_DIGEST_FILE"
  IMAGE_DIGEST="$digest"
  IMAGE_ID="$(image_id_for_ref "$ref")"
  if [ -n "$digest" ]; then
    log "recorded last good digest ${digest}"
  else
    log "last good digest unavailable for ${ref}; recorded an empty digest and will fall back to tag on rollback"
  fi
}

# Tag and digest commit together (#113 F3). A failed redirect may already have
# truncated the digest, so both anchors are copied back; a failed copy is not swallowed.
_last_good_copy() {
  [ ! -f "$1" ] || cp -- "$1" "$2"
}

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
  digest="$(image_digest_for_ref "$ref")"
  backup="$(mktemp -d "${STATE_DIR}/.last-good-prev.XXXXXX")" || return 1
  _last_good_copy "$GOOD_TAG_FILE" "$backup/last_good_tag" || { rm -rf -- "$backup"; return 1; }
  _last_good_copy "$GOOD_DIGEST_FILE" "$backup/last_good_digest" || { rm -rf -- "$backup"; return 1; }
  if ! { printf '%s\n' "$tag" > "$GOOD_TAG_FILE" && printf '%s\n' "$digest" > "$GOOD_DIGEST_FILE"; }; then
    _last_good_restore "$backup" "$STATE_DIR" || { rm -rf -- "$backup"; return 1; }
    rm -rf -- "$backup"
    return 1
  fi
  rm -rf -- "$backup"
  IMAGE_DIGEST="$digest"
  IMAGE_ID="$(image_id_for_ref "$ref")"
  if [ -z "$digest" ]; then
    log "last good digest unavailable for ${ref}; recorded an empty digest and will fall back to tag on rollback"
    return 0
  fi
  log "recorded last good digest ${digest}"
}

json_quote() {
  local value="$1"
  value=${value//\\/\\\\}
  value=${value//\"/\\\"}
  value=${value//$'\n'/\\n}
  value=${value//$'\r'/\\r}
  value=${value//$'\t'/\\t}
  printf '"%s"' "$value"
}

write_deploy_result() {
  local outcome="$1" finished_at result result_tmp
  finished_at="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  printf -v result '{"schema_version":1,"deploy_id":%s,"git_sha":%s,"tag":%s,"image_id":%s,"image_digest":%s,"image_source":%s,"outcome":%s,"probe":{"status":%s,"final_code":%s,"attempts":%d,"elapsed_s":%d},"finished_at":%s}' \
    "$(json_quote "$DEPLOY_ID")" \
    "$(json_quote "$GIT_SHA")" \
    "$(json_quote "$GIT_SHA")" \
    "$(json_quote "$IMAGE_ID")" \
    "$(json_quote "$IMAGE_DIGEST")" \
    "$(json_quote "$IMAGE_SOURCE")" \
    "$(json_quote "$outcome")" \
    "$(json_quote "$PROBE_STATUS")" \
    "$(json_quote "$PROBE_FINAL_CODE")" \
    "$PROBE_ATTEMPTS" \
    "$PROBE_ELAPSED_S" \
    "$(json_quote "$finished_at")"
  if ! result_tmp="$(mktemp "${RESULT_FILE}.tmp.XXXXXX")"; then
    echo "::warning::failed to create temporary deploy result file" >&2
    return 1
  fi
  if ! printf '%s\n' "$result" > "$result_tmp"; then
    rm -f -- "$result_tmp" || true
    echo "::warning::failed to write temporary deploy result file" >&2
    return 1
  fi
  if ! mv -f -- "$result_tmp" "$RESULT_FILE"; then
    rm -f -- "$result_tmp" || true
    echo "::warning::failed to atomically replace deploy result file" >&2
    return 1
  fi
  echo "[deploy][evidence] result-json: ${result}"
}

is_positive_integer() {
  [[ "$1" =~ ^[1-9][0-9]*$ ]]
}

is_non_negative_integer() {
  [[ "$1" =~ ^[0-9]+$ ]]
}

if [ "${INTENT_FILE_ENABLED:-}" = "true" ]; then
  if [ -n "${D3_DEFERRED_INTENT_SCRIPT:-}" ]; then
    _deferred_intent_src="$D3_DEFERRED_INTENT_SCRIPT"
  else
    _deferred_intent_src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deferred_intent.sh"
  fi
  if [ ! -r "$_deferred_intent_src" ]; then
    log "INTENT_FILE_ENABLED=true requires deferred_intent.sh next to this script"
    exit 1
  fi
  . "$_deferred_intent_src"
  unset -v _deferred_intent_src
  validate_deferred_intent_config
fi
if ! is_positive_integer "$RECONCILE_CMD_TIMEOUT"; then
  log "RECONCILE_CMD_TIMEOUT must be a positive integer, got: ${RECONCILE_CMD_TIMEOUT}"
  exit 1
fi

# --- local registry input validation (opt-in; only runs when LOCAL_IMAGE is set) ---
# 校验 LOCAL_IMAGE 的 host[:port] 前缀部分(第一个 "/" 之前),拒绝协议前缀
# (http://)、凭据(user:pass@host)、多余路径——这些一旦混进镜像引用,会连同下面
# 的 docker pull/tag 命令行和 log 一起被打进部署日志,凭据因此发生泄漏。
# 错误信息里绝不回显原值,只说期望格式,否则校验本身就成了泄漏点。
#
# 首尾字符必须是字母/数字(OCR round-2 finding #7,high):不锚定首字符的话,
# 形如 "--evil-flag"(不含 "/")的值能通过 `[A-Za-z0-9.-]+`,而
# `"$DOCKER_BIN" pull "${LOCAL_IMAGE}:${tag}"` 会把它解析成
# `docker pull --evil-flag:tag`——docker CLI 把它当 flag 而不是镜像名,是真实的
# CLI flag 注入面。与 scripts/push_to_acr.sh 里同一个正则同步修。
is_valid_registry_host() {
  [[ "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]+)?$ ]]
}

if [ -n "$LOCAL_IMAGE" ]; then
  local_registry_host="${LOCAL_IMAGE%%/*}"
  if ! is_valid_registry_host "$local_registry_host"; then
    log "LOCAL_IMAGE has an invalid registry host — expected host[:port] with no scheme prefix, credentials, or path"
    exit 1
  fi
  # LOCAL_PULL_RETRIES=0 会让本地路径的 while 循环一次都不执行 —— 表现和"本地
  # registry 不可达"完全一样:每次都静默回退 ACR,而没有任何信号说明新链路根本
  # 没生效。这正是要防的静默降级,必须是显式配置错误,不能被 bash 算术悄悄当 0
  # 处理后伪装成"永远走 ACR 兜底"。
  if ! is_positive_integer "$LOCAL_PULL_RETRIES"; then
    log "LOCAL_PULL_RETRIES must be a positive integer, got: ${LOCAL_PULL_RETRIES}"
    exit 1
  fi
  # 上限同样是防静默降级的另一半(OCR round-3 finding #3):这条快速路径存在的
  # 唯一理由就是"本地是同网段直连,预算必须远小于 ACR 的 150s"——不设上限的话,
  # 一次误配置(比如抄错成三位数)就会让"本地优先"在实际效果上退化成"本地几乎
  # 总是先拖住部署很久才轮到 ACR",违背这条快速路径本身的设计意图。上限选取
  # 与 push_to_acr.sh 的 PUSH_MAX_ATTEMPTS(<=3)同精神:给个足够宽松、但确实
  # 挡住"整数量级"误配置的硬顶。
  if [ "$LOCAL_PULL_RETRIES" -gt 5 ]; then
    log "LOCAL_PULL_RETRIES must not exceed 5, got: ${LOCAL_PULL_RETRIES}"
    exit 1
  fi
  if ! is_non_negative_integer "$LOCAL_PULL_RETRY_DELAY"; then
    log "LOCAL_PULL_RETRY_DELAY must be a non-negative integer, got: ${LOCAL_PULL_RETRY_DELAY}"
    exit 1
  fi
  if [ "$LOCAL_PULL_RETRY_DELAY" -gt 5 ]; then
    log "LOCAL_PULL_RETRY_DELAY must not exceed 5, got: ${LOCAL_PULL_RETRY_DELAY}"
    exit 1
  fi
fi

# --- pull with retry + local fallback ----------------------------------------
# 单发 docker pull 碰上 registry 网络抖动(EOF/reset/timeout)会整场判死;而 SHA tag
# 由发布端首次推送后复用,本地已有的同 tag 镜像(回滚残留/预热)按不可变 SHA 身份识别 —— registry 单独挂
# 不应该拦下部署(2026-07-09 n305→ACR 间歇抖,imflow 因此 9 连败)。
#
# 为什么 PULL_RETRIES 默认是 6(而不是 3):2026-07-28 10:20 CST 从部署目标机 n305
# 对 crpi-0vsre5argteykh9m.cn-guangzhou.personal.cr.aliyuncs.com/v2/ 连续发 20 次
# HTTPS 探测,结果 OK=16 FAIL=4(失败率 20%),且失败成簇出现(第 11、12 次连续失
# 败),表现为 TCP connect 挂死到超时 —— 与 2026-07-27 晚间部署日志里的
# "dial tcp 8.134.34.201:443: i/o timeout" 一致。旧预算 PULL_RETRIES=3 配线性退避
# delay*attempt(10+20=30 秒)小于观测到的坏窗口,导致 2026-07-27 当晚三次部署
# (13:00 / 15:12 / 16:24 UTC)全部因 3/3 pull 失败而中止。retries=6 把总等待预算
# 提到 10+20+30+40+50=150 秒(线性退避算法不变,只调次数),足以跨过实测到的成簇
# 失败窗口。该链路问题在 hosted runner 时代就存在,不是 self-hosted 迁移引入的。
#
# 本地 registry 快速路径(opt-in,LOCAL_IMAGE 非空才生效):2026-07-27 实测同网段
# 端到端拉取只要 0.458 秒,真出问题大概率是"整个不可达"而不是"抖一下就好"——
# 照搬上面 ACR 的 150 秒累计预算纯属浪费等待。默认 2 次、基础延迟 1 秒(线性退避
# 1+2=3 秒)就足够分辨"能连"与"连不上",连不上就快速切到下面完全未改动的 ACR
# 预算,不会把总部署时长拖长。拉到的字节 retag 成规范名 ${ACR_IMAGE}:${tag} ——
# 下游 deploy_tag()/last_good_tag/回滚只认这个名字,不关心字节来自哪个 registry
# (两个 registry 接收的是同一 SHA tag 对应的发布镜像)。
pull_from_local_registry() {
  local tag="$1" attempt=1
  while [ "$attempt" -le "$LOCAL_PULL_RETRIES" ]; do
    if "$DOCKER_BIN" pull "${LOCAL_IMAGE}:${tag}"; then
      if "$DOCKER_BIN" tag "${LOCAL_IMAGE}:${tag}" "${ACR_IMAGE}:${tag}"; then
        log "pulled ${LOCAL_IMAGE}:${tag} from local registry, retagged as ${ACR_IMAGE}:${tag}"
        return 0
      fi
      log "local registry pull succeeded but retag to ${ACR_IMAGE}:${tag} failed — falling back to ACR"
      echo "::warning::local registry pull failed, fell back to ACR (retag-failed)" >&2
      return 1
    fi
    log "local registry pull attempt ${attempt}/${LOCAL_PULL_RETRIES} failed for ${LOCAL_IMAGE}:${tag}"
    [ "$attempt" -lt "$LOCAL_PULL_RETRIES" ] && sleep $((LOCAL_PULL_RETRY_DELAY * attempt))
    attempt=$((attempt + 1))
  done
  log "local registry unreachable after ${LOCAL_PULL_RETRIES} attempts — falling back to ACR"
  echo "::warning::local registry pull failed, fell back to ACR (pull-failed)" >&2
  return 1
}

pull_image() {
  local ref="$1" attempt=1
  local tag="${ref##*:}"
  IMAGE_SOURCE="acr"
  if [[ "$ref" != *@* ]] && [ -n "$LOCAL_IMAGE" ]; then
    if pull_from_local_registry "$tag"; then
      IMAGE_SOURCE="local"
      return 0
    fi
    IMAGE_SOURCE="acr-fallback"
  fi
  while [ "$attempt" -le "$PULL_RETRIES" ]; do
    if "$DOCKER_BIN" pull "$ref"; then return 0; fi
    log "pull attempt ${attempt}/${PULL_RETRIES} failed for ${ref}"
    [ "$attempt" -lt "$PULL_RETRIES" ] && sleep $((PULL_RETRY_DELAY * attempt))
    attempt=$((attempt + 1))
  done
  if "$DOCKER_BIN" image inspect "$ref" >/dev/null 2>&1; then
    log "registry unreachable but ${ref} already local — proceeding"
    return 0
  fi
  log "pull failed ${PULL_RETRIES}x and ${ref} not local — aborting"
  return 1
}

compose_list_services() {
  local config_rc=0 services=""
  # stderr stays on the log. A rc=0 warning must not become a service name
  # that rollback then feeds to `compose up` (ci-templates#137).
  services="$(
    cd "$DEPLOY_DIR" && "$DOCKER_BIN" compose config --services
  )" || config_rc=$?
  if [ "$config_rc" -ne 0 ]; then
    log "compose config --services failed; compose up will not run" >&2
    return 1
  fi
  printf '%s\n' "$services"
  return 0
}

validate_oneshot_services() {
  local svc all_services="" invalid=""
  [ -z "$ONESHOT_SERVICES" ] && return 0
  all_services="$(compose_list_services)" || return 1
  for svc in $ONESHOT_SERVICES; do
    if ! printf '%s\n' "$all_services" | grep -qx "$svc"; then
      invalid="${invalid:+$invalid }$svc"
    fi
  done
  if [ -n "$invalid" ]; then
    log "oneshot_services references unknown compose service(s): $invalid" >&2
    return 1
  fi
  return 0
}

rollback_compose_services() {
  local svc all_services="" keep=""
  all_services="$(compose_list_services)" || return 1
  for svc in $all_services; do
    case " $ONESHOT_SERVICES " in
      *" $svc "*) ;;
      *) keep="${keep:+$keep }$svc" ;;
    esac
  done
  if [ -z "$keep" ]; then
    log "rollback refused: oneshot_services covers every compose service; nothing would remain to run" >&2
    return 1
  fi
  printf '%s\n' $keep
  return 0
}

oneshot_schema_hint() {
  [ -z "$ONESHOT_SERVICES" ] && return 0
  log "hint: this release may have run one-shot/migration services; the previous application version may be incompatible with the current database schema — manual verification required"
}

# --- deploy a specific tag: pull (if remote) + retag + compose up ------------
deploy_tag() {
  local ref="$1"
  if [[ "$ref" != *@* ]]; then
    ref="${ACR_IMAGE}:${ref}"
  fi
  log "deploying ${ref}"
  pull_image "$ref" || return $?
  "$DOCKER_BIN" tag "$ref" "${IMAGE_NAME}:latest" || return $?
  if [ "$ROLLBACK_MODE" -eq 0 ]; then
    validate_oneshot_services || return $?
  fi
  if [ "$ROLLBACK_MODE" -eq 1 ] && [ -n "$ONESHOT_SERVICES" ]; then
    local svc_list="" list_rc=0
    svc_list="$(rollback_compose_services)" || list_rc=$?
    if [ "$list_rc" -ne 0 ]; then
      return 1
    fi
    # shellcheck disable=SC2086
    ( cd "$DEPLOY_DIR" && "$DOCKER_BIN" compose up -d --no-deps $svc_list )
  else
    ( cd "$DEPLOY_DIR" && "$DOCKER_BIN" compose up -d )
  fi
}

# --- health probe: returns 0 if the service answers as expected --------------
health_probe() {
  if [ -z "$HEALTHCHECK_URL" ]; then
    PROBE_STATUS="skipped"
    PROBE_FINAL_CODE=""
    PROBE_ATTEMPTS=0
    PROBE_ELAPSED_S=0
    log "no HEALTHCHECK_URL, skipping probe"
    return 0
  fi
  log "warmup ${HEALTHCHECK_WARMUP}s before probing ${HEALTHCHECK_URL}"
  sleep "$HEALTHCHECK_WARMUP"
  local attempt=1 probe_attempts="" probe_started=$SECONDS
  while [ "$attempt" -le "$HEALTHCHECK_RETRIES" ]; do
    local code curl_rc
    if code="$("$CURL_BIN" -s -o /dev/null -w '%{http_code}' \
             --max-time "$HEALTHCHECK_TIMEOUT" "$HEALTHCHECK_URL")"; then
      curl_rc=0
    else
      curl_rc=$?
    fi
    [ -n "$code" ] || code="000"
    PROBE_FINAL_CODE="$code"
    PROBE_ATTEMPTS="$attempt"
    PROBE_ELAPSED_S=$((SECONDS - probe_started))
    if [ -n "$probe_attempts" ]; then
      probe_attempts+=",${code}(curl=${curl_rc})"
    else
      probe_attempts="${code}(curl=${curl_rc})"
    fi
    if [ "$code" = "$HEALTHCHECK_EXPECT_STATUS" ] && [ "$curl_rc" -eq 0 ]; then
      PROBE_STATUS="ok"
      log "health probe OK (attempt ${attempt}, status ${code})"
      echo "[deploy][evidence] probe-attempts: ${probe_attempts}"
      return 0
    fi
    if [ "$code" = "$HEALTHCHECK_EXPECT_STATUS" ]; then
      log "health probe attempt ${attempt}/${HEALTHCHECK_RETRIES} got '${code}' but curl rc=${curl_rc} (transport incomplete)"
    else
      log "health probe attempt ${attempt}/${HEALTHCHECK_RETRIES} got '${code}', want ${HEALTHCHECK_EXPECT_STATUS}"
    fi
    attempt=$((attempt + 1))
    [ "$attempt" -le "$HEALTHCHECK_RETRIES" ] && sleep "$HEALTHCHECK_INTERVAL"
  done
  PROBE_STATUS="failed"
  echo "[deploy][evidence] probe-attempts: ${probe_attempts}"
  return 1
}

# Lock-held docker bound. 124 = timeout → caller maps to rc=5.
reconcile_docker() {
  timeout --kill-after=1s "${RECONCILE_CMD_TIMEOUT}s" "$DOCKER_BIN" "$@"
  local rc=$?
  if (( rc == 124 || rc == 137 )); then
    echo "::error::image reconcile timed out after ${RECONCILE_CMD_TIMEOUT}s holding host lock" >&2
    return 124
  fi
  return "$rc"
}

# Post-promote identity check; caller maps non-zero to rc=5. Must hold fd9.
reconcile_deployed_image() {
  local expected_id="<unavailable>" latest_id="<unavailable>"
  local expected_rc=0 latest_rc=0 compose_rc=0 inspect_rc=0 config_rc=0
  local running_match=0 running_ids="<none>"
  local compose_args=(compose)
  local all_services_output="" all_svc non_oneshot_services=()
  local compose_output="" container_id image_id
  local reconcile_rc=0

  all_services_output="$(
    cd "$DEPLOY_DIR" && reconcile_docker "${compose_args[@]}" config --services
  )" || config_rc=$?
  if [ "$config_rc" -eq 124 ]; then
    return 1
  fi
  if [ "$config_rc" -ne 0 ]; then
    echo "::error::image reconcile could not list compose services" >&2
    return 1
  fi

  while IFS= read -r all_svc; do
    [ -n "$all_svc" ] || continue
    case " $ONESHOT_SERVICES " in
      *" $all_svc "*) ;;
      *) non_oneshot_services+=("$all_svc") ;;
    esac
  done <<< "$all_services_output"

  if [ "${#non_oneshot_services[@]}" -eq 0 ]; then
    echo "::error::image reconcile refused: oneshot_services covers every compose service; no long-running service is available for reconciliation; cannot prove this SHA is running in production" >&2
    return 1
  fi

  if expected_id="$(reconcile_docker image inspect "${ACR_IMAGE}:${GIT_SHA}" --format '{{.Id}}')"; then
    [ -n "$expected_id" ] || { expected_id="<empty>"; expected_rc=1; }
  else
    expected_rc=$?
    if [ "$expected_rc" -eq 124 ]; then
      return 1
    fi
    expected_id="<inspect failed>"
  fi

  if latest_id="$(reconcile_docker image inspect "${IMAGE_NAME}:latest" --format '{{.Id}}')"; then
    [ -n "$latest_id" ] || { latest_id="<empty>"; latest_rc=1; }
  else
    latest_rc=$?
    if [ "$latest_rc" -eq 124 ]; then
      return 1
    fi
    latest_id="<inspect failed>"
  fi

  compose_output="<compose ps failed>"
  if compose_output="$(
    cd "$DEPLOY_DIR" && reconcile_docker "${compose_args[@]}" ps -q --status running "${non_oneshot_services[@]}"
  )"; then
    running_ids=""
    while IFS= read -r container_id; do
      [ -n "$container_id" ] || continue
      image_id="<inspect failed>"
      if image_id="$(reconcile_docker inspect "$container_id" --format '{{.Image}}')"; then
        running_ids="${running_ids}${container_id}=${image_id}"$'\n'
        [ "$image_id" = "$expected_id" ] && running_match=1
      else
        inspect_rc=$?
        if [ "$inspect_rc" -eq 124 ]; then
          return 1
        fi
        running_ids="${running_ids}${container_id}=<inspect failed>"$'\n'
      fi
    done <<< "$compose_output"
    [ -n "$running_ids" ] || running_ids="<none>"
  else
    compose_rc=$?
    if [ "$compose_rc" -eq 124 ]; then
      return 1
    fi
    running_ids="<compose ps failed>"
  fi

  echo "image reconcile values:"
  printf '  expected_id=%s\n' "$expected_id"
  printf '  latest_id=%s\n' "$latest_id"
  printf '  running_ids=%s\n' "$running_ids"

  if [ "$expected_rc" -ne 0 ]; then
    echo "::error::image reconcile expected SHA image is unavailable: ${ACR_IMAGE}:${GIT_SHA} (expected_id=${expected_id})"
    reconcile_rc=1
  fi
  if [ "$latest_rc" -ne 0 ]; then
    echo "::error::image reconcile latest tag could not be inspected: ${IMAGE_NAME}:latest (latest_id=${latest_id})"
    reconcile_rc=1
  elif [ "$expected_rc" -ne 0 ]; then
    echo "::error::image reconcile latest tag cannot be compared because expected_id is unavailable (latest_id=${latest_id})"
    reconcile_rc=1
  elif [ "$latest_id" != "$expected_id" ]; then
    echo "::error::image reconcile latest tag mismatch: expected_id=${expected_id}, latest_id=${latest_id} (if this service has a concurrent or alternative deploy source, this can also mean a newer deploy superseded this run)"
    reconcile_rc=1
  fi
  if [ "$compose_rc" -ne 0 ]; then
    echo "::error::image reconcile could not list running containers with docker compose ps -q --status running (running_ids=${running_ids})"
    reconcile_rc=1
  elif [ "$expected_rc" -ne 0 ]; then
    echo "::error::image reconcile running container cannot be compared because expected_id is unavailable (running_ids=${running_ids})"
    reconcile_rc=1
  elif [ "$running_match" -ne 1 ]; then
    echo "::error::image reconcile running container mismatch: expected_id=${expected_id}, running_ids=${running_ids}"
    reconcile_rc=1
  fi

  if [ "$reconcile_rc" -ne 0 ]; then
    return 1
  fi
  echo "::notice::image reconcile passed: ${GIT_SHA} is the image ID used by latest and at least one running container"
  return 0
}

# last_good_tag is a past success. Skip only when every long-running service
# still has a running container on the image it should have (ci-templates#144).
# One matching container does not cover a missing sibling, and a third-party
# sidecar is not required to run this release's image.
running_release_matches_expected() {
  local expected_id="" services_output="" config_json="" class_output=""
  local config_rc=0 json_rc=0 class_rc=0 ps_rc=0 side_rc=0 saw=0
  local all_svc svc container_id image_id cids_output="" rendered="" side_id=""
  local class_svc class_kind class_image classified=0
  local -a non_oneshot_services=() target_services=() sidecar_services=()
  local -A is_target=() rendered_image=()

  services_output="$(cd "$DEPLOY_DIR" && "$DOCKER_BIN" compose config --services)" || config_rc=$?
  if [ "$config_rc" -ne 0 ]; then
    log "same-SHA running-image check: could not list services; redeploying"
    return 1
  fi
  while IFS= read -r all_svc; do
    [ -n "$all_svc" ] || continue
    case " $ONESHOT_SERVICES " in
      *" $all_svc "*) ;;
      *) non_oneshot_services+=("$all_svc") ;;
    esac
  done <<< "$services_output"
  if [ "${#non_oneshot_services[@]}" -eq 0 ]; then
    log "same-SHA running-image check: no long-running service; redeploying"
    return 1
  fi
  if ! expected_id="$("$DOCKER_BIN" image inspect "${ACR_IMAGE}:${GIT_SHA}" --format '{{.Id}}')"; then
    log "same-SHA running-image check: expected image disappeared; redeploying"
    return 1
  fi
  [ -n "$expected_id" ] || {
    log "same-SHA running-image check: expected image id is empty; redeploying"
    return 1
  }

  # A stand-in with no rendered model, or no python3, keeps the old reading:
  # every non-oneshot service is part of this release. A real model splits
  # third-party sidecars (redis, postgres) from the image this SHA built.
  config_json="$(cd "$DEPLOY_DIR" && "$DOCKER_BIN" compose config --format json 2>/dev/null)" || json_rc=$?
  if [ "$json_rc" -eq 0 ] && [ -n "$config_json" ] && command -v python3 >/dev/null 2>&1; then
    class_output="$(
      IMAGE_NAME="$IMAGE_NAME" ACR_IMAGE="$ACR_IMAGE" GIT_SHA="$GIT_SHA" \
      SERVICES="$(printf '%s\n' "${non_oneshot_services[@]}")" \
      python3 -c '
import json, os, sys
payload = json.load(sys.stdin)
services = [item for item in os.environ["SERVICES"].split("\n") if item]
image_name = os.environ["IMAGE_NAME"]
acr = os.environ["ACR_IMAGE"]
sha = os.environ["GIT_SHA"]
exact = {f"{image_name}:latest", f"{image_name}:{sha}", f"{acr}:latest", f"{acr}:{sha}"}
prefixes = (f"{image_name}:", f"{acr}:")
for svc in services:
    image = payload["services"][svc]["image"]
    if not isinstance(image, str) or not image:
        sys.exit(1)
    kind = "target" if image in exact or image.startswith(prefixes) else "sidecar"
    sys.stdout.write(f"{svc}\t{kind}\t{image}\n")
' <<<"$config_json"
    )" || class_rc=$?
  fi
  if [ "$class_rc" -eq 0 ] && [ -n "$class_output" ]; then
    while IFS=$'\t' read -r class_svc class_kind class_image; do
      [ -n "$class_svc" ] || continue
      rendered_image["$class_svc"]="$class_image"
      if [ "$class_kind" = target ]; then
        is_target["$class_svc"]=1
        target_services+=("$class_svc")
      else
        sidecar_services+=("$class_svc")
      fi
    done <<< "$class_output"
  fi
  classified=$(( ${#target_services[@]} + ${#sidecar_services[@]} ))
  if [ "$classified" -ne "${#non_oneshot_services[@]}" ]; then
    target_services=("${non_oneshot_services[@]}")
    sidecar_services=()
    is_target=()
    for svc in "${target_services[@]}"; do is_target["$svc"]=1; done
  fi
  if [ "${#target_services[@]}" -eq 0 ]; then
    log "same-SHA running-image check: no target service; redeploying"
    return 1
  fi

  for svc in "${non_oneshot_services[@]}"; do
    cids_output=""
    ps_rc=0
    cids_output="$(cd "$DEPLOY_DIR" && "$DOCKER_BIN" compose ps -q --status running "$svc")" || ps_rc=$?
    if [ "$ps_rc" -ne 0 ]; then
      log "same-SHA running-image check: could not list containers for ${svc}; redeploying"
      return 1
    fi
    saw=0
    while IFS= read -r container_id; do
      [ -n "$container_id" ] || continue
      saw=1
      if [ -n "${is_target[$svc]+x}" ]; then
        if ! image_id="$("$DOCKER_BIN" inspect "$container_id" --format '{{.Image}}')"; then
          log "same-SHA running-image check: container ${container_id} inspect failed; redeploying"
          return 1
        fi
        if [ "$image_id" != "$expected_id" ]; then
          log "same-SHA running-image check: image mismatch expected ${expected_id}, container ${container_id} has ${image_id}; redeploying"
          return 1
        fi
      else
        rendered="${rendered_image[$svc]:-}"
        side_id=""
        side_rc=0
        if [ -n "$rendered" ]; then
          side_id="$("$DOCKER_BIN" image inspect "$rendered" --format '{{.Id}}' 2>/dev/null)" || side_rc=$?
        fi
        if [ "$side_rc" -eq 0 ] && [ -n "$side_id" ]; then
          if ! image_id="$("$DOCKER_BIN" inspect "$container_id" --format '{{.Image}}')"; then
            log "same-SHA running-image check: container ${container_id} inspect failed; redeploying"
            return 1
          fi
          if [ "$image_id" != "$side_id" ]; then
            log "same-SHA running-image check: sidecar ${svc} image mismatch; redeploying"
            return 1
          fi
        fi
      fi
    done <<< "$cids_output"
    if [ "$saw" -ne 1 ]; then
      log "same-SHA running-image check: service ${svc} has no running container; redeploying"
      return 1
    fi
  done
  return 0
}

# Shared rollback primitive for probe failure and forward deploy_tag failure.
# Caller must only invoke this when prev_good is non-empty and != GIT_SHA.
# last_good_tag is left unchanged. Sets DEPLOY_OUTCOME. Returns 1 or 4.
rollback_to_prev_good() {
  local prev_good="$1"
  local prev_good_digest="$2"
  local rollback_rc=0
  local rollback_ref=""

  log "rolling back to previous good tag ${prev_good}"
  ROLLBACK_MODE=1
  rollback_ref="$ACR_IMAGE:$prev_good"
  if [ -n "$prev_good_digest" ]; then
    rollback_ref="$ACR_IMAGE@$prev_good_digest"
    log "rolling back by last good digest $prev_good_digest"
  fi
  if [ -n "$prev_good_digest" ]; then
    deploy_tag "$rollback_ref" || rollback_rc=$?
  else
    deploy_tag "$prev_good" || rollback_rc=$?
  fi
  ROLLBACK_MODE=0
  if [ "$rollback_rc" -ne 0 ]; then
    log "rollback to ${prev_good} failed (rc=${rollback_rc}); production state is uncertain"
    DEPLOY_OUTCOME="rollback_unhealthy"
    event exit
    return 4
  fi
  if health_probe; then
    # last_good_tag intentionally left at ${prev_good}; the bad tag is NOT promoted
    DEPLOY_OUTCOME="rolled_back"
    IMAGE_DIGEST="$prev_good_digest"
    IMAGE_ID="$(image_id_for_ref "$rollback_ref")"
    log "rollback to ${prev_good} complete; old version passed the same-budget health probe"
    event exit
    return 1
  fi
  log "rollback health probe FAILED for ${prev_good}; production state is uncertain"
  oneshot_schema_hint
  DEPLOY_OUTCOME="rollback_unhealthy"
  IMAGE_DIGEST="$prev_good_digest"
  IMAGE_ID="$(image_id_for_ref "$rollback_ref")"
  event exit
  return 4
}

# --- critical section, serialized per host via flock -------------------------
do_deploy() {
  event enter
  mkdir -p "$STATE_DIR"

  local prev_good="" prev_good_digest="" deploy_rc=0 compose_ps container_logs compose_ps_rc=0 container_logs_rc=0
  [ -f "$GOOD_TAG_FILE" ] && prev_good="$(cat "$GOOD_TAG_FILE")"
  [ -f "$GOOD_DIGEST_FILE" ] && prev_good_digest="$(cat "$GOOD_DIGEST_FILE")"
  local seed_module="$(dirname -- "${BASH_SOURCE[0]}")/seed_baseline.sh"
  if [[ -e "$GOOD_TAG_FILE" || -L "$GOOD_TAG_FILE" || -e "$GOOD_DIGEST_FILE" || -L "$GOOD_DIGEST_FILE" ]]; then
    [ -r "$seed_module" ] && . "$seed_module"; echo '::warning::running-container baseline not seeded: last-good state already exists' >&2
  elif { [[ ! -r "$seed_module" ]] || . "$seed_module"; } && declare -F seed_baseline_from_running_container >/dev/null; then
    seed_baseline_from_running_container
  else
    echo '::warning::running-container baseline not seeded: seed_baseline.sh module unavailable' >&2
  fi

  if [ "$prev_good" = "$GIT_SHA" ]; then
    local expected_ref="$ACR_IMAGE:$GIT_SHA" present_rc=0
    # rc captured so set -e cannot turn a missing tag into a script exit.
    # Pulling a pruned tag back is not evidence the containers run it: the
    # running check always happens after the tag is local again (#144).
    "$DOCKER_BIN" image inspect --format '{{.Id}}' "$expected_ref" >/dev/null 2>&1 || present_rc=$?
    if [ "$present_rc" -ne 0 ]; then
      pull_image "$expected_ref" || deploy_rc=$?
      if [ "$deploy_rc" -ne 0 ]; then
        log "deploy of $GIT_SHA failed (rc=$deploy_rc)"
        DEPLOY_OUTCOME=deploy_failed
        event exit
        return "$deploy_rc"
      fi
    fi
    if running_release_matches_expected; then
      log "this SHA already in last_good_tag; skip forward deploy; reconcile only"
      # deploy_tag() normally creates the "${IMAGE_NAME}:latest" alias before
      # reconcile; restore it here so reconcile's latest==expected assertion
      # does not false-red when latest was pruned on the host.
      local tag_rc=0
      "$DOCKER_BIN" tag "$expected_ref" "${IMAGE_NAME}:latest" || tag_rc=$?
      if [ "$tag_rc" -ne 0 ]; then
        log "deploy of $GIT_SHA failed (rc=$tag_rc)"
        DEPLOY_OUTCOME=deploy_failed
        event exit
        return "$tag_rc"
      fi
      record_last_good_identity "$expected_ref"
      DEPLOY_OUTCOME="skipped_already_deployed"
      event exit
      return 0
    fi
    log "this SHA is last_good_tag but not what is running; deploying it again"
  fi

  deploy_tag "$GIT_SHA" || deploy_rc=$?
  if [ "$deploy_rc" -ne 0 ]; then
    log "deploy of $GIT_SHA failed (rc=$deploy_rc)"
  elif health_probe; then
    promote_last_good "$GIT_SHA" "$ACR_IMAGE:$GIT_SHA" || { log "last_good tag and digest were not recorded together" >&2; DEPLOY_OUTCOME="deploy_failed"; event exit; return 1; }
    DEPLOY_OUTCOME="deployed"
    log "deploy of ${GIT_SHA} healthy; recorded as last good"
    event exit
    return 0
  else
    log "health probe FAILED for ${GIT_SHA}"
    echo "[deploy][evidence] compose-ps:"
    compose_ps=""
    compose_ps="$(
      cd "$DEPLOY_DIR" && timeout --kill-after=1s "${EVIDENCE_TIMEOUT}s" \
        "$DOCKER_BIN" compose ps 2>&1
    )" || compose_ps_rc=$?
    if [ "$compose_ps_rc" -eq 124 ]; then
      log "[deploy][evidence] compose-ps timed out after ${EVIDENCE_TIMEOUT}s"
    elif [ "$compose_ps_rc" -ne 0 ]; then
      log "[deploy][evidence] compose-ps failed (rc=${compose_ps_rc})"
    fi
    printf '%s\n' "$compose_ps" | sed 's/^/[deploy][evidence] /' || true
    echo "[deploy][evidence] container-logs:"
    container_logs=""
    container_logs="$(
      cd "$DEPLOY_DIR" && timeout --kill-after=1s "${EVIDENCE_TIMEOUT}s" \
        "$DOCKER_BIN" compose logs --tail 100 --no-color 2>&1
    )" || container_logs_rc=$?
    if [ "$container_logs_rc" -eq 124 ]; then
      log "[deploy][evidence] container-logs timed out after ${EVIDENCE_TIMEOUT}s"
    elif [ "$container_logs_rc" -ne 0 ]; then
      log "[deploy][evidence] container-logs failed (rc=${container_logs_rc})"
    fi
    printf '%s\n' "$container_logs" | sed 's/^/[deploy][evidence] /' || true
  fi

  if [ -n "$prev_good" ] && [ "$prev_good" != "$GIT_SHA" ]; then
    if [ "$deploy_rc" -ne 0 ]; then
      log "rollback triggered by forward deploy failure; last_good will not be updated to ${GIT_SHA}"
    fi
    rollback_to_prev_good "$prev_good" "$prev_good_digest" || return $?
  fi
  if [ "$deploy_rc" -ne 0 ]; then
    DEPLOY_OUTCOME="deploy_failed"
    event exit
    return "$deploy_rc"
  fi
  log "no previous good tag to roll back to"
  DEPLOY_OUTCOME="rollback_unhealthy"
  event exit
  return 4
}

# --- busy-lock deploy gate (opt-in; BUSY_LOCK_FILE empty = skip entirely) ----
# 服务任务持 LOCK_SH，部署拿忙锁 LOCK_EX 后再拿 HOST_LOCK；这是固定顺序。
# 争 HOST_LOCK 时忙锁须立即释放再休眠，保持 admission 开放；拿齐后忙锁覆盖
# compose、探针和回滚，最终先释放 HOST_LOCK、再释放忙锁。
mkdir -p "$(dirname "$HOST_LOCK")" 2>/dev/null || true
exec 9>"$HOST_LOCK"

if [ -n "$BUSY_LOCK_FILE" ]; then
  if ! is_positive_integer "$BUSY_LOCK_TIMEOUT"; then
    log "BUSY_LOCK_TIMEOUT must be a positive integer, got: ${BUSY_LOCK_TIMEOUT}"
    exit 1
  fi
  # pre-pull outside all locks: shrinks the admission-closed window to seconds
  pull_image "${ACR_IMAGE}:${GIT_SHA}"
  if [ ! -e "$BUSY_LOCK_FILE" ]; then
    log "WARN: busy lock file ${BUSY_LOCK_FILE} missing — service side may not hold locks yet; creating it, proceeding WITHOUT drain protection"
    mkdir -p "$(dirname "$BUSY_LOCK_FILE")"
    : >> "$BUSY_LOCK_FILE"   # append-open 的空操作：绝不 truncate，只是把文件创建出来
  fi
  # 容器创建的锁文件可能只对部署用户可读；只读 fd 同样支持 flock(2) 排他锁。
  exec 8<"$BUSY_LOCK_FILE"

  _deadline=$(( SECONDS + BUSY_LOCK_TIMEOUT ))
  while :; do
    _remain=$(( _deadline - SECONDS ))
    if [ "$_remain" -le 0 ]; then
      log "service busy: host deploy lock busy through the whole ${BUSY_LOCK_TIMEOUT}s budget — DEFERRED, old container kept"
      [ "${INTENT_FILE_ENABLED:-}" = "true" ] && D3_DEPLOY_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")" write_deferred_intent; exit 3
    fi
    _frc=0; flock -w "$_remain" -x 8 || _frc=$?
    if [ "$_frc" -eq 1 ]; then
      log "service busy: busy lock not acquired within budget — DEFERRED, old container kept"
      [ "${INTENT_FILE_ENABLED:-}" = "true" ] && D3_DEPLOY_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")" write_deferred_intent; exit 3
    elif [ "$_frc" -ne 0 ]; then
      log "flock on busy lock failed with rc=${_frc} (not a lock timeout — config or host problem)"
      exit 1
    fi
    # rc=1 仅代表争锁；flock 其他错误必须 fail fast。
    _hrc=0; flock -n 9 || _hrc=$?
    if [ "$_hrc" -eq 0 ]; then
      break            # 两把锁同时在手 → 替换窗口开始
    fi
    if [ "$_hrc" -ne 1 ]; then
      log "flock on host lock failed (rc=${_hrc} — not lock contention)"
      exit 1
    fi
    flock -u 8         # 整机锁被别的部署占着:立即放掉忙锁,admission 重新打开
    # Clamp sleep to remaining budget so BUSY_LOCK_TIMEOUT is never exceeded.
    _nap=$(( _deadline - SECONDS ))
    if [ "$_nap" -gt 5 ]; then _nap=5; fi
    if [ "$_nap" -gt 0 ]; then sleep "$_nap"; fi
  done
  log "busy lock + host deploy lock both acquired (admission closed until replace completes)"
fi

flock 9
if [ "${INTENT_FILE_ENABLED:-}" = "true" ]; then
  admission_rc=0
  if [ "${D3_DEFERRED_REPLAY:-}" = "true" ]; then
    validate_deferred_replay_admission || admission_rc=$?
  else
    admit_online_deploy || admission_rc=$?
  fi
  if [ "$admission_rc" -ne 0 ]; then
    flock -u 9
    [ -n "$BUSY_LOCK_FILE" ] && flock -u 8
    exit "$admission_rc"
  fi
fi
rc=0
do_deploy || rc=$?
if [ -z "$DEPLOY_OUTCOME" ]; then
  echo "::error::internal invariant violation: do_deploy returned without setting DEPLOY_OUTCOME (rc=${rc}); deploy result receipt will not be written"
else
  if [ "$rc" -eq 0 ]; then
    log "image reconcile starting (host lock still held)"
    if ! reconcile_deployed_image; then
      echo "::error::image reconcile assertion failed; deployment may have succeeded, but production image identity is not proven"
      DEPLOY_OUTCOME="reconcile_failed"
      rc=5
    fi
  fi
  write_deploy_result "$DEPLOY_OUTCOME" || echo "::error::failed to write deploy result"
fi
flock -u 9
# 先放主机锁，再放忙锁；忙锁须覆盖部署、探针和回滚全过程。
[ -n "$BUSY_LOCK_FILE" ] && flock -u 8
exit $rc
