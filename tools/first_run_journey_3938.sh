#!/usr/bin/env bash
# Disposable default Compose product journeys (MoonLadderStudios/MoonMind#3938,
# MoonLadderStudios/MoonMind#4356, MoonLadderStudios/MoonMind#4502).
#
# Boots the default deployment file (docker-compose.yaml) in an isolated
# moonmind-test-* project with no .env, no inherited provider credentials,
# no login caches, and no seeded person, then drives the real application
# through its published API and compiled dashboard:
#
#   ./tools/first_run_journey_3938.sh               # fresh instance
#   ./tools/first_run_journey_3938.sh --upgrade     # eligible upgrade
#   ./tools/first_run_journey_3938.sh --controller  # Settings Operations
#                                                   # through the controller
#   ./tools/first_run_journey_3938.sh --two-owners  # upgrade, then more owners
#
# Fresh: tools/single_user_journey_checks.py reads the settings/preset
# catalogs, submits one task with the dashboard's default repository as a
# deferred start (and redelivers it), attaches an artifact, dispatches a
# recurring definition, and saves a preset; the vector_free phase then
# proves the running candidate is vector-free at its live boundaries
# (MoonLadderStudios/MoonMind#4114: live /healthz and /openapi.json carry
# no vector backend, and one task-envelope request with an explicit
# retired vector requirement is rejected with 422 and creates no
# execution); the browser opens the built
# dashboard on that work; the workflow worker restarts; the browser cancels
# the deferred task from its workflow page and the API must report it
# canceled; a synthetic credential is bound through an instance setting;
# everything saved is read back; the binding is released. A controlled-provider
# scratch task then generates and saves a report, with API download checked
# after its host and owned workspace are removed.
#
# Upgrade: an account-era release from before the guarded single-user
# conversion (FIRST_RUN_3938_UPGRADE_FROM_REVISION, its published image and
# its own docker-compose.yaml) is deployed from a git worktree, and the same
# work is saved and canceled there. The worktree is then checked out at the
# candidate revision in place, as an operator's update would, and the stack
# is updated by the production controller against the same volumes and state
# directories. Controller admission crosses a controlled pull refusal, lost
# acknowledgment after apply, observer restart and delayed API startup. The
# same operation resumes verification once without another apply. The API
# startup log must show the guarded
# conversion classifying the retained data as one eligible operator, and the
# deployment controller's own conversion check, run against the live stack,
# must record it as published (a fresh install must record fresh_init). The
# saved work, settings, credential binding, and preset content and step IDs
# must remain readable. Only the precomputed scope-removal catalog digest
# transition is allowed; saved source evidence stays unchanged. A new journey
# then runs on the upgraded instance.
#
# Controller: the candidate is deployed from a disposable worktree (so its
# controller state never lands in the operator's checkout) with its own
# controller link network. Before a controller exists, a Settings Operations
# update is refused with the host repair route and creates no workflow. The
# real deploy/controller bootstrap then installs the controller state and the
# real controller server starts beside the stack. The compiled dashboard
# submits an update to it and sees the controller's operation with its
# requested target, observed installed state, original error, logs, and
# Retry. The API is replaced; a fresh page reconnects to the same operation
# without submitting again and retries it. The API must then show one
# controller-owned operation whose retry kept its first failure and no
# workflow-backed update. The controller has no Docker daemon, so every
# attempt fails at image staging and no stack is mutated.
#
# Two owners: the last single-operator release before resources had owners is
# deployed, saves the fresh journey's work plus a connection, a provider
# profile, a schedule naming both, a run and its output, and is updated in
# place as above. The same ids, bindings and bytes must come back and the
# original schedule must launch again with its saved binding. The API is then
# started through tools/two_owner_journey_api.py, which lets a request name its
# owner by cookie: two more people save work under the operator's names, and
# every way to list, read, edit or launch another owner's work by id must
# answer as if it did not exist. The API finally returns to its normal command,
# ignores that cookie, and passes the fresh journey. Login stays off; this does
# not cover sign-in or the separation of hosts and containers.
#
# Any failed, missing, or unobserved step exits non-zero. Deferred/canceled
# startup coverage is followed by a scratch task on a controlled provider:
# an actual process generates bytes inside its admitted host, then production
# save/finalization and owned cleanup run. The saved archive is downloaded
# before and after workspace removal. External model catalog observation and
# native-turn execution are controlled; no live-provider availability is claimed.
# The eligible upgrade must publish. Unsupported personal data still refuses
# without mutation; that refusal fails this lane and remains a distinct
# preservation case in the PostgreSQL conversion suite.
#
# Teardown is project-owned (down --remove-orphans on this project only; no
# global prune). Credential-bearing named volumes are re-scoped to the
# project so a persistent host never leaks operator credentials into the run.
# Logs are bounded and redacted.
#
# Requirements: docker compose, python3, node with the repository's
# Playwright dependency (npm ci && npx playwright install chromium).
#
# Environment:
#   MOONMIND_TEST_COMPOSE_PROJECT_NAME  default moonmind-test-first-run-3938
#                                       (moonmind-test-upgrade-4356 with --upgrade,
#                                       moonmind-test-controller-4502 with --controller,
#                                       moonmind-test-two-owners with --two-owners,
#                                       which first removes that project's own
#                                       leftover containers and volumes)
#   MOONMIND_IMAGE                      candidate image under test
#                                       (default ghcr.io/moonladderstudios/moonmind:latest;
#                                       CI sets this to the checkout build)
#   FIRST_RUN_3938_UPGRADE_FROM_REVISION
#                                       release the upgrade starts from
#                                       (default 2c67aeb959482d17a72d75dea7766e1a8ee8adf0,
#                                       the last published main build before
#                                       the #4346 guarded conversion; with
#                                       --two-owners
#                                       3abf96c350f28d79700bc46a73a40449eda5b5f9,
#                                       the last one before resources had owners)
#   FIRST_RUN_3938_UPGRADE_FROM         image the upgrade starts from (default
#                                       ghcr.io/moonladderstudios/moonmind:sha-<revision>)
#   FIRST_RUN_3938_API_BASE             default derived from the Compose
#                                       binding (MOONMIND_API_PUBLISH_HOST /
#                                       MOONMIND_API_HOST_PORT)
#   FIRST_RUN_3938_LOG_DIR              default var/artifacts/first-run-3938
#   MOONMIND_TEST_CLEANUP_TIMEOUT       seconds each teardown or diagnostics
#                                       Compose command may take (default 120)
#   FIRST_RUN_3938_WORKER_TOPOLOGY      optional separate/combined comparison;
#                                       fresh journeys only, asyncio debug on
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/docker-compose.yaml"

MODE="fresh"
case "${1:-}" in
  "") ;;
  --upgrade) MODE="upgrade" ;;
  --controller) MODE="controller" ;;
  --two-owners) MODE="two-owners" ;;
  *)
    echo "Usage: $0 [--upgrade|--controller|--two-owners]" >&2
    exit 2
    ;;
esac

DEFAULT_UPGRADE_FROM_REVISION=2c67aeb959482d17a72d75dea7766e1a8ee8adf0
if [[ "$MODE" == "upgrade" ]]; then
  PROJECT_NAME="${MOONMIND_TEST_COMPOSE_PROJECT_NAME:-moonmind-test-upgrade-4356}"
elif [[ "$MODE" == "two-owners" ]]; then
  PROJECT_NAME="${MOONMIND_TEST_COMPOSE_PROJECT_NAME:-moonmind-test-two-owners}"
  DEFAULT_UPGRADE_FROM_REVISION=3abf96c350f28d79700bc46a73a40449eda5b5f9
elif [[ "$MODE" == "controller" ]]; then
  PROJECT_NAME="${MOONMIND_TEST_COMPOSE_PROJECT_NAME:-moonmind-test-controller-4502}"
else
  PROJECT_NAME="${MOONMIND_TEST_COMPOSE_PROJECT_NAME:-moonmind-test-first-run-3938}"
fi
project_name_regex='^moonmind-test(-[a-z0-9][a-z0-9_-]*)?$'
if [[ ! "$PROJECT_NAME" =~ $project_name_regex ]]; then
  echo "Error: MOONMIND_TEST_COMPOSE_PROJECT_NAME must be 'moonmind-test' or start with 'moonmind-test-' (got '$PROJECT_NAME')." >&2
  exit 2
fi

# Derive the API URL from the binding the deployment publishes. A wildcard
# publish host is not dialable, so the client uses loopback.
PUBLISH_HOST="${MOONMIND_API_PUBLISH_HOST:-127.0.0.1}"
PUBLISH_PORT="${MOONMIND_API_HOST_PORT:-7000}"
if [[ "$PUBLISH_HOST" == "0.0.0.0" || "$PUBLISH_HOST" == "::" ]]; then
  PUBLISH_HOST="127.0.0.1"
fi
API_BASE="${FIRST_RUN_3938_API_BASE:-http://$PUBLISH_HOST:$PUBLISH_PORT}"
CANDIDATE_IMAGE="${MOONMIND_IMAGE:-ghcr.io/moonladderstudios/moonmind:latest}"
UPGRADE_FROM_REVISION="${FIRST_RUN_3938_UPGRADE_FROM_REVISION:-$DEFAULT_UPGRADE_FROM_REVISION}"
UPGRADE_FROM="${FIRST_RUN_3938_UPGRADE_FROM:-ghcr.io/moonladderstudios/moonmind:sha-$UPGRADE_FROM_REVISION}"
LOG_DIR="${FIRST_RUN_3938_LOG_DIR:-$REPO_ROOT/var/artifacts/first-run-3938}/$MODE"

export CODEX_VOLUME_NAME="$PROJECT_NAME-codex-auth"
export CLAUDE_VOLUME_NAME="$PROJECT_NAME-claude-auth"
export MOONMIND_SECRETS_VOLUME_NAME="$PROJECT_NAME-secrets"
export MOONMIND_SESSION_KEYS_VOLUME_NAME="$PROJECT_NAME-session-keys"
export MOONMIND_RETRIEVAL_STATE_VOLUME_NAME="$PROJECT_NAME-retrieval-state"
export MOONMIND_SCANNER_FEEDS_VOLUME_NAME="$PROJECT_NAME-scanner-feeds"
export MOONMIND_UNREAL_CCACHE_VOLUME_NAME="$PROJECT_NAME-unreal-ccache"
export MOONMIND_UNREAL_UBT_VOLUME_NAME="$PROJECT_NAME-unreal-ubt"

# Never attach generated execution to a caller's named workspace or networks.
export MOONMIND_AGENT_WORKSPACES_VOLUME_NAME="$PROJECT_NAME-agent-workspaces"
export MOONMIND_CONTROL_PLANE_NETWORK="${PROJECT_NAME}_control-plane-network"
export MOONMIND_DOCKER_PROXY_NETWORK="${PROJECT_NAME}_docker-proxy-network"
export MOONMIND_DEPLOYMENT_CONTROLLER_NETWORK="${PROJECT_NAME}_deployment-controller-network"
export MOONMIND_SANDBOX_EGRESS_NETWORK="${PROJECT_NAME}_sandbox-egress-network"
export MOONMIND_RESTRICTED_EGRESS_NETWORK="${PROJECT_NAME}_restricted-egress-network"
export MOONMIND_OMNIGENT_EGRESS_NETWORK="${PROJECT_NAME}_omnigent-egress-network"

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  COMPOSE_CMD=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE_CMD=(docker-compose)
else
  echo "Error: docker compose CLI is not available." >&2
  exit 127
fi
for tool in python3 node curl; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "Error: $tool is required for the journey." >&2
    exit 127
  fi
done

# Deploy from disposable worktrees so runtime state cannot change the caller
# checkout. The upgrade starts at the old release and retains that worktree.
DEPLOY_DIR="$REPO_ROOT"
COMPOSE_OVERRIDES=()
ISOLATION_OVERRIDE=""

# Teardown and failure diagnostics pass a leading time bound in seconds so a
# stuck daemon cannot hold the run open. It applies when coreutils timeout
# exists; stock macOS lacks it, so there the command stays unbounded.
CLEANUP_TIMEOUT="${MOONMIND_TEST_CLEANUP_TIMEOUT:-120}"
compose() {
  local -a bound=()
  if [[ "$1" =~ ^[0-9]+$ ]]; then
    if command -v timeout >/dev/null 2>&1; then
      bound=(timeout --kill-after=10s "$1s")
    fi
    shift
  fi
  local isolation=()
  if [[ -n "$ISOLATION_OVERRIDE" && -f "$ISOLATION_OVERRIDE" ]]; then
    isolation=(-f "$ISOLATION_OVERRIDE")
  fi
  ${bound[@]+"${bound[@]}"} "${COMPOSE_CMD[@]}" --project-name "$PROJECT_NAME" \
    -f "$DEPLOY_DIR/docker-compose.yaml" ${isolation[@]+"${isolation[@]}"} ${COMPOSE_OVERRIDES[@]+"${COMPOSE_OVERRIDES[@]}"} \
    --project-directory "$DEPLOY_DIR" "$@"
}

redact() {
  sed -u -E -e 's/sk-[A-Za-z0-9_.-]+/***/g' -e 's/(ghp_|github_pat_)[A-Za-z0-9_]+/***/g' \
    -e 's/(key=)[^[:space:];&]+/\1***/g'
}

JOURNEY_FAILED=1
ENV_STASH_DIR=""
UPGRADE_REGISTRY=""
UPGRADE_CONTROLLER_IMAGE=""
WORKER_MEASUREMENT_PID=""
WORKER_MEASUREMENT_PHASE=""
stop_worker_measurement() {
  if [[ -n "$WORKER_MEASUREMENT_PID" ]]; then
    python3 "$SCRIPT_DIR/worker_runtime_measurements.py" mark \
      --phase-file "$WORKER_MEASUREMENT_PHASE" --phase stop \
      || echo "Note: measurement stop marker unavailable; continuing teardown." >&2
    kill -TERM "$WORKER_MEASUREMENT_PID" 2>/dev/null || true
    wait "$WORKER_MEASUREMENT_PID" || true
    WORKER_MEASUREMENT_PID=""
  fi
}
cleanup() {
  stop_worker_measurement
  if [[ "$JOURNEY_FAILED" != "0" ]]; then
    mkdir -p "$LOG_DIR" 2>/dev/null || true
    compose "$CLEANUP_TIMEOUT" logs --no-color --tail 300 2>/dev/null | redact \
      > "$LOG_DIR/compose-logs-tail.log" 2>/dev/null || true
    compose "$CLEANUP_TIMEOUT" ps -a 2>/dev/null > "$LOG_DIR/compose-ps.log" || true
    echo "Journey failed; bounded redacted logs are in $LOG_DIR." >&2
  fi
  docker rm -f "$PROJECT_NAME-peer-host" >/dev/null 2>&1 || true
  compose "$CLEANUP_TIMEOUT" down --remove-orphans >/dev/null 2>&1 || true
  if [[ -n "$UPGRADE_REGISTRY" ]]; then
    docker rm -f -v "$UPGRADE_REGISTRY" >/dev/null 2>&1 || true
    docker image rm "$UPGRADE_CONTROLLER_IMAGE" >/dev/null 2>&1 || true
  fi
  if [[ "$DEPLOY_DIR" != "$REPO_ROOT" ]]; then
    # Containers may leave root-owned state behind; remove what this user
    # can and let git forget the worktree.
    git -C "$REPO_ROOT" worktree remove --force "$DEPLOY_DIR" >/dev/null 2>&1 \
      || rm -rf "$DEPLOY_DIR" 2>/dev/null || true
    git -C "$REPO_ROOT" worktree prune >/dev/null 2>&1 || true
  fi
  if [[ -n "$ENV_STASH_DIR" && -f "$ENV_STASH_DIR/.env" ]]; then
    mv "$ENV_STASH_DIR/.env" "$REPO_ROOT/.env"
    rmdir "$ENV_STASH_DIR" 2>/dev/null || true
  fi
}
trap cleanup EXIT

# The default install reads no .env. A preceding helper
# (./tools/test_integration.sh) may have generated one; stash it for the run
# and restore it on exit without deleting the caller's file.
if [[ -f "$REPO_ROOT/.env" ]]; then
  ENV_STASH_DIR="$(mktemp -d "${TMPDIR:-/tmp}/first-run-3938-env-stash.XXXXXX")"
  mv "$REPO_ROOT/.env" "$ENV_STASH_DIR/.env"
  echo "Note: stashed $REPO_ROOT/.env for the disposable default install; it is restored on exit." >&2
fi
for inherited in GOOGLE_API_KEY GEMINI_API_KEY OPENAI_API_KEY ANTHROPIC_API_KEY \
  OPENROUTER_API_KEY OPENCODE_API_KEY GITHUB_PAT GH_TOKEN GITHUB_TOKEN; do
  unset "$inherited" || true
done

mkdir -p "$LOG_DIR/state"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
STATE_DIR="$LOG_DIR/state"
# "without-controller" leaves out the release's integrated controller.
prepare_isolation_override() {
  # The controller remaps every Compose file from this checkout into its helper.
  # Keep the override on that mount and outside Git so the upgrade preserves it.
  ISOLATION_OVERRIDE="$DEPLOY_DIR/var/first-run-journey/isolation.json"
  mkdir -p "$(dirname "$ISOLATION_OVERRIDE")"
  # Render only this release's base: a source-name overlay must never add
  # removed workers to the candidate during an upgrade. Rebuild after checkout.
  "${COMPOSE_CMD[@]}" --project-name "$PROJECT_NAME" -f "$DEPLOY_DIR/docker-compose.yaml" \
    --project-directory "$DEPLOY_DIR" --profile '*' config --format json | \
    python3 -c '
import json, os, sys
from pathlib import Path
keys = (
    "MOONMIND_CONTROL_PLANE_NETWORK", "MOONMIND_DOCKER_PROXY_NETWORK",
    "MOONMIND_SANDBOX_EGRESS_NETWORK", "MOONMIND_RESTRICTED_EGRESS_NETWORK",
    "MOONMIND_OMNIGENT_EGRESS_NETWORK",
)
environment = {key: os.environ[key] for key in keys}
services = json.load(sys.stdin)["services"]
overrides = {
    name: {"environment": environment} for name in services
    if name in ("api", "omnigent-runtime-bootstrap") or name.startswith("temporal-worker-")
}
# The controller journey starts without one, then installs a no-daemon server
# to exercise Settings failure/reconnect handling. The two-owner source starts
# without one because the cutover helper updates it and needs the controller
# state to itself. Every other start keeps the integrated controller.
if sys.argv[2] == "without-controller" and "controller" in services:
    overrides["controller"] = {"profiles": ["journey-controller-intentionally-absent"]}
Path(sys.argv[1]).write_text(json.dumps({"services": overrides}))
' "$ISOLATION_OVERRIDE" "${1:-}"
}

# Start from this disposable project's own empty volumes. Only resources
# Compose labeled with the project are looked at, so nothing else can go.
remove_leftovers() {
  local label="label=com.docker.compose.project=$PROJECT_NAME" left
  left="$(docker ps -aq --filter "$label")"
  # shellcheck disable=SC2086 # one argument per container ID or volume name
  [[ -z "$left" ]] || docker rm -f $left >/dev/null
  left="$(docker volume ls -q --filter "$label")"
  # shellcheck disable=SC2086
  [[ -z "$left" ]] || docker volume rm $left >/dev/null || true
  left="$(docker volume ls -q --filter "$label")"
  if [[ -n "$left" ]]; then
    echo "Error: volumes of an earlier $PROJECT_NAME run remain: $left" >&2
    exit 1
  fi
}

prepare_worker_measurement() {
  local topology="${FIRST_RUN_3938_WORKER_TOPOLOGY:-}" override
  [[ -n "$topology" ]] || return 0
  if [[ "$MODE" != fresh || ( "$topology" != separate && "$topology" != combined ) ]]; then
    echo "Error: worker comparison requires a fresh separate or combined journey." >&2
    exit 2
  fi
  override="$DEPLOY_DIR/var/first-run-journey/workers.json"
  compose config --format json | python3 "$SCRIPT_DIR/worker_runtime_measurements.py" \
    override --topology "$topology" --debug > "$override"
  COMPOSE_OVERRIDES+=(-f "$override")
  WORKER_MEASUREMENT_PHASE="$STATE_DIR/measurement-phase"
  python3 "$SCRIPT_DIR/worker_runtime_measurements.py" mark \
    --phase-file "$WORKER_MEASUREMENT_PHASE" --phase startup
  python3 "$SCRIPT_DIR/worker_runtime_measurements.py" record \
    --project "$PROJECT_NAME" --topology "$topology" \
    --revision "$CANDIDATE_REVISION" \
    --phase-file "$WORKER_MEASUREMENT_PHASE" \
    --interval "${FIRST_RUN_3938_MEASUREMENT_INTERVAL:-5}" \
    --output "$LOG_DIR/worker-runtime-measurements.json" \
    > "$LOG_DIR/worker-runtime-measurements.log" 2>&1 &
  WORKER_MEASUREMENT_PID=$!
}

worker_measurement_phase() {
  [[ -n "$WORKER_MEASUREMENT_PID" ]] || return 0
  python3 "$SCRIPT_DIR/worker_runtime_measurements.py" mark \
    --phase-file "$WORKER_MEASUREMENT_PHASE" --phase "$1"
  if [[ "$1" == *idle ]]; then
    sleep "${FIRST_RUN_3938_MEASUREMENT_IDLE_SECONDS:-20}"
  fi
}

record_provenance() {
  {
    echo "journey=$MODE project=$PROJECT_NAME compose_file=docker-compose.yaml"
    echo "revision=$(git -c safe.directory='*' -C "$DEPLOY_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
    echo "moonmind_image=$MOONMIND_IMAGE"
    echo "image identities (provenance, not an equality gate):"
    compose images 2>/dev/null || true
  } | redact | tee -a "$LOG_DIR/provenance.log"
}

# Keep early pull/create evidence and the final diagnostics with receipt timestamps.
# The Linux CI runner uses unbuffered sed above so quiet phases retain their timing.
record_startup_output() {
  python3 -u -c '
from collections import deque
from datetime import datetime, timezone
import sys

limit = 5000
tail = deque(maxlen=40)
count = 0
sys.stdin.reconfigure(errors="replace")
with open(sys.argv[1], "w", encoding="utf-8") as output:
    for line in sys.stdin:
        timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        stamped = f"{timestamp} {line.rstrip(chr(10))}\n"
        count += 1
        tail.append((count, stamped))
        if count <= limit:
            output.write(stamped)
            output.flush()
    retained_tail = [line for index, line in tail if index > limit]
    omitted = max(0, count - limit - len(retained_tail))
    if omitted:
        output.write(f"startup output truncated: {count} lines; {omitted} omitted between first {limit} and final {len(tail)}\n")
    output.writelines(retained_tail)
for _, line in tail:
    sys.stdout.write(line)
' "$1"
}

compose_startup() {
  local phase="$1" attempt="$2" started="$SECONDS"
  local output_file="$LOG_DIR/compose-startup-$phase-$attempt.log"
  local -a statuses
  compose up -d --wait --wait-timeout 600 2>&1 | redact | record_startup_output "$output_file"
  statuses=("${PIPESTATUS[@]}")
  if (( statuses[1] != 0 || statuses[2] != 0 )); then
    echo "Error: startup diagnostics failed; refusing to retry Compose for a logging failure." >&2
    exit 1
  fi
  if ! printf "compose-startup phase=%s attempt=%s elapsed_seconds=%s exit_status=%s\n" \
    "$phase" "$attempt" "$((SECONDS - started))" "${statuses[0]}" | tee -a "$output_file"; then
    echo "Error: startup diagnostics summary failed." >&2
    exit 1
  fi
  return "${statuses[0]}"
}

bring_up() {
  local attempts="${1:-1}" attempt=1 phase="${2:-candidate}"
  echo "Bringing up $PROJECT_NAME on $MOONMIND_IMAGE..." | redact
  until compose_startup "$phase" "$attempt"; do
    if (( attempt >= attempts )); then
      echo "Error: compose up failed for $MOONMIND_IMAGE." >&2
      exit 1
    fi
    compose ps 2>&1 | redact > "$LOG_DIR/compose-ps-wait-$attempt.log"
    echo "compose up --wait reported an unhealthy service on $MOONMIND_IMAGE; waiting again ($attempt/$attempts)..." | redact
    attempt=$((attempt + 1))
  done
  local healthy=0
  for _ in $(seq 1 60); do
    if curl -fsS "$API_BASE/healthz" > "$LOG_DIR/healthz.json" 2>/dev/null; then
      healthy=1
      break
    fi
    sleep 5
  done
  if [[ "$healthy" != "1" ]]; then
    echo "Error: API never became healthy at $API_BASE/healthz." >&2
    exit 1
  fi
  python3 - "$LOG_DIR/healthz.json" <<'EOF'
import json, sys
health = json.load(open(sys.argv[1]))
problems = [
    key for key, bad in (
        ("status", health.get("status") != "ok"),
        ("db", health.get("db") != "connected"),
        ("migration_required", bool(health.get("migration_required"))),
        ("setup_required", bool(health.get("setup_required"))),
    ) if bad
]
if problems:
    sys.exit(f"Error: /healthz reports {problems}: {health}")
print(f"healthz ok (uptime {health.get('uptime_seconds')}s)")
EOF
  record_provenance
  record_resource_footprint "$phase" || echo "Note: resource footprint capture failed for $phase." >&2
}

# Older upgrade sources and the isolated split measurement still use the old
# workflow service; remove this lookup when those source topologies retire.
workflow_worker_service() {
  if [[ "${FIRST_RUN_3938_WORKER_TOPOLOGY:-}" == separate ]]; then
    echo temporal-worker-workflow
    return
  fi
  compose config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
print("temporal-worker-workflow" if "temporal-worker-workflow" in services
      and "temporal-worker-core" not in services else "temporal-worker-core")
'
}

# MoonLadderStudios/MoonMind#3937: a bounded account of what the ready
# installation keeps running, so a change's idle cost is measured rather than
# assumed. The upgrade journey records its old release as "source" and the
# candidate on the same runner. It is evidence, not a gate: an unavailable
# observation is recorded and never fails the journey.
record_resource_footprint() {
  local phase="$1" scratch output="$LOG_DIR/resource-footprint-$1.log"
  scratch="$(mktemp -d "${TMPDIR:-/tmp}/first-run-3938-footprint.XXXXXX")"
  compose --profile '*' config --format json > "$scratch/config.json" 2>/dev/null \
    || compose config --format json > "$scratch/config.json" 2>/dev/null || true
  docker ps --filter "label=com.docker.compose.project=$PROJECT_NAME" \
    --format '{{.ID}}\t{{.Label "com.docker.compose.service"}}' > "$scratch/ps.txt" 2>/dev/null || true
  if [[ -s "$scratch/ps.txt" ]]; then
    # shellcheck disable=SC2046 # one argument per container ID
    docker stats --no-stream --format '{{json .}}' $(cut -f1 "$scratch/ps.txt") \
      > "$scratch/stats.jsonl" 2>/dev/null || true
  fi
  local top_status=0 workflow_service
  workflow_service="$(workflow_worker_service)"
  compose top "$workflow_service" > "$scratch/top.txt" 2> "$scratch/top.err" || top_status=$?
  echo "$top_status" > "$scratch/top.status"
  python3 - "$phase" "$scratch" "$workflow_service" <<'EOF' 2>&1 | redact > "$output"
import json, re, sys
from pathlib import Path

phase, scratch, workflow_service = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
units = {"b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9,
         "kib": 2**10, "mib": 2**20, "gib": 2**30}

def read(name):
    path = scratch / name
    return path.read_text(errors="replace") if path.is_file() else ""

def mib(usage):
    value, unit = re.match(r"\s*([\d.]+)\s*([A-Za-z]+)", usage.split("/")[0]).groups()
    return float(value) * units[unit.lower()] / 2**20

try:
    services = json.loads(read("config.json"))["services"]
    running = dict(line.split("\t", 1) for line in read("ps.txt").splitlines() if "\t" in line)
    stats = [json.loads(line) for line in read("stats.jsonl").splitlines() if line.strip()]
    if not running or not stats:
        raise ValueError("no running project containers were observed")
    for row in stats:
        row["service"] = next((service for cid, service in running.items()
                               if cid.startswith(row["ID"]) or row["ID"].startswith(cid)), "?")
        row["mib"] = mib(row["MemUsage"])
except Exception as error:
    print(f"footprint phase={phase} unavailable: {type(error).__name__}: {error}")
    raise SystemExit(0)

profiled = {name: spec["profiles"] for name, spec in services.items() if spec.get("profiles")}
init = sorted({
    dependency
    for spec in services.values()
    if isinstance(spec.get("depends_on"), dict)
    for dependency, condition in spec["depends_on"].items()
    if (condition or {}).get("condition") == "service_completed_successfully"
} - set(profiled))
observed = set(running.values())
label = lambda name: f"{name}[{','.join(profiled.get(name, ['unmodeled']))}]"
print("long-lived:", *sorted(set(services) - set(init) - set(profiled)))
print("one-shot init:", *init)
print("optional profiles (not running):", *(label(n) for n in sorted(set(profiled) - observed)))
print("on-demand (profile service running):",
      *(label(n) for n in sorted(observed - (set(services) - set(profiled)))))
print("running containers (snapshot after up --wait):")
for row in sorted(stats, key=lambda row: row["service"]):
    print(f"  {row['service']:<40} mem={row['mib']:.0f}MiB cpu={row['CPUPerc']} pids={row['PIDs']} {row['Name']}")

# Current Compose prints one table ("SERVICE  #  UID  PID ... CMD"); older
# releases print a container name and a "UID  PID ... CMD" table per container.
top = read("top.txt")
is_header = lambda fields: {"UID", "PID", "CMD"} <= set(fields) and fields[-1] == "CMD"
columns, processes = 0, []
for line in top.splitlines():
    fields = line.split()
    if is_header(fields):
        columns = len(fields)
    elif columns and len(fields) >= columns:
        processes.append(line.split(None, columns - 1)[-1])
python = [command for command in processes
          if command.split()[0].rsplit("/", 1)[-1].startswith("python")]
print(f"{workflow_service} processes (compose top):")
print(top.rstrip() or "  (no output)")
top_status = read("top.status").strip() or "unknown"
print(f"compose top exit_status={top_status}", read("top.err").strip())
counted = lambda items: len(items) if processes and top_status == "0" else "unavailable"
print(
    f"footprint phase={phase} running_containers={len(stats)} "
    f"memory_mib={round(sum(row['mib'] for row in stats))} "
    f"workflow_worker_processes={counted(processes)} "
    f"workflow_worker_python_processes={counted(python)} "
    f"workflow_worker_memory_mib="
    f"{round(sum(row['mib'] for row in stats if row['service'] == workflow_service))}"
)
EOF
  rm -rf "$scratch"
  grep '^footprint ' "$output" || true
}

# What a step's host can open from its own network. Evidence, not a gate: an
# unavailable observation is reported and never fails the journey.
record_host_network_reach() {
  local output="$LOG_DIR/host-network-reach.json" peer="$PROJECT_NAME-peer-host"
  local network="$MOONMIND_OMNIGENT_EGRESS_NETWORK" status=0 item service address gateway
  # The launcher's network, capability and privilege flags for a host.
  local -a host=(--rm --network "$network" --cap-drop ALL --security-opt no-new-privileges --entrypoint python)
  local -a targets=()
  for item in postgres:5432 temporal:7233 minio:9000 api:8000 omnigent:8000 docker-proxy:2375; do
    service="${item%%:*}"
    # Compose names do not resolve across networks, so dial every address.
    for address in $(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' \
      "$(compose ps -q "$service" 2>/dev/null)" 2>/dev/null); do
      targets+=("$service=$address:${item##*:}")
    done
  done
  gateway="$(docker network inspect --format '{{range .IPAM.Config}}{{.Gateway}} {{end}}' "$network" 2>/dev/null || true)"
  for address in $gateway; do
    targets+=("published-temporal=$address:7233" "published-minio=$address:${MINIO_API_PORT:-9000}" \
      "published-omnigent=$address:${OMNIGENT_PORT:-8000}" "published-api=$address:${MOONMIND_API_HOST_PORT:-7000}")
  done
  docker run -d --name "$peer" "${host[@]}" "$MOONMIND_IMAGE" -m http.server 6767 >/dev/null 2>&1 || true
  docker run -i "${host[@]}" "$MOONMIND_IMAGE" - ${targets[@]+"${targets[@]}"} \
    "omnigent-by-name=omnigent:8000" "other-host=$peer:6767" \
    --proxy omnigent-egress-proxy:3129 \
    --via "GET http://omnigent:8000/v1/sessions" --via "GET http://api:8000/api/settings" \
    --via "GET http://minio:9000/" --via "GET http://temporal:7233/" --via "CONNECT postgres:5432" \
    < "$SCRIPT_DIR/host_network_reach.py" 2> >(redact >&2) | redact > "$output" || status=$?
  docker rm -f "$peer" >/dev/null 2>&1 || true
  return "$status"
}

checks() {
  python3 "$SCRIPT_DIR/single_user_journey_checks.py" "$1" \
    --api-base "$API_BASE" --state-file "$STATE_DIR/$2.json" --label "$2" \
    "${@:3}" 2>&1 | redact
}

browser() {
  node "$SCRIPT_DIR/single_user_journey_browser.mjs" "$API_BASE" "$STATE_DIR/$1.json" "${2:-view}"
}

# Deploy committed HEAD without writing runtime or controller state into the
# caller checkout. The same disposable-source owner serves fresh/controller runs.
prepare_disposable_source() {
  CANDIDATE_REVISION="$(git -C "$REPO_ROOT" rev-parse HEAD)"
  if [[ -n "$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no)" ]]; then
    echo "Note: the journey deploys committed HEAD ($CANDIDATE_REVISION); uncommitted changes are not deployed." >&2
  fi
  DEPLOY_DIR="$(mktemp -d "${TMPDIR:-/tmp}/moonmind-first-run.XXXXXX")"
  git -C "$REPO_ROOT" worktree add --detach --quiet "$DEPLOY_DIR" "$CANDIDATE_REVISION"
  export MOONMIND_DEPLOYMENT_CONTROLLER_NETWORK="${PROJECT_NAME}_deployment-controller-network"
}

# Before a controller exists Settings Operations refuses an update with the
# host repair route; it never starts another updater.
require_controller_absent() {
  checks controller_absent "$1"
}

# The real deploy/controller bootstrap writes the deployment-owned state and
# the real controller server runs beside the stack under its link alias. Its
# own image is not published yet (MoonLadderStudios/MoonMind#4500), so it
# runs from the candidate image, which carries Python and the Docker CLI,
# pinned by the image ID bootstrap records. It has no Docker daemon: it
# derives its Compose target and records each attempt, image staging fails,
# and no stack can be mutated.
install_controller() {
  local state_dir="$DEPLOY_DIR/deploy/state/controller" image_id port
  image_id="$(docker image inspect "$MOONMIND_IMAGE" --format '{{.Id}}')"
  python3 "$DEPLOY_DIR/deploy/controller/bootstrap.py" install --repo "$DEPLOY_DIR" \
    --image "${MOONMIND_IMAGE%%[:@]*}@$image_id" \
    --target-network "$MOONMIND_DEPLOYMENT_CONTROLLER_NETWORK" \
    --target-project "$PROJECT_NAME" 2>&1 | redact
  port="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["port"])' \
    "$state_dir/controller-identity.json")"
  mkdir -p "$STATE_DIR"
  cat > "$STATE_DIR/controller-override.yaml" <<EOF
services:
  moonmind-controller-journey:
    image: "$MOONMIND_IMAGE"
    entrypoint: ["python", "/opt/moonmind-controller/server.py", "--no-legacy-probe"]
    environment:
      MOONMIND_CONTROLLER_MANAGED: "1"
      MOONMIND_CONTROLLER_STATE_DIR: /var/lib/moonmind-controller
      MOONMIND_CONTROLLER_PORT: "$port"
      MOONMIND_CONTROLLER_TARGET_REPO: "$DEPLOY_DIR"
      DOCKER_HOST: unix:///var/run/moonmind-journey-has-no-docker.sock
    volumes:
      - ./deploy/controller:/opt/moonmind-controller:ro
      - ./deploy/state/controller:/var/lib/moonmind-controller
      - .:$DEPLOY_DIR:ro
    networks:
      deployment-controller-network:
        aliases:
          - moonmind-controller
    restart: "no"
EOF
  COMPOSE_OVERRIDES=(-f "$STATE_DIR/controller-override.yaml")
  compose up -d moonmind-controller-journey 2>&1 | redact | tail -n 5
  checks controller_ready "$1"
}

replace_api() {
  echo "Replacing the API container..."
  compose up -d --no-deps --force-recreate --wait --wait-timeout 300 api 2>&1 | redact | tail -n 5
}

controller_journey() {
  local label="$1"
  require_controller_absent "$label"
  install_controller "$label"
  browser "$label" controller-submit
  replace_api
  browser "$label" controller-reconnect
  checks controller "$label"
}

cancel_from_dashboard() {
  browser "$1" cancel
  checks canceled "$1"
}

# Deploy the old release from its own tree so its docker-compose.yaml and
# bind-mounted files match its image. CI checks out one commit, so fetch the
# release revision when it is missing.
prepare_upgrade_source() {
  if ! git -C "$REPO_ROOT" cat-file -e "$UPGRADE_FROM_REVISION^{commit}" 2>/dev/null; then
    git -C "$REPO_ROOT" fetch --no-tags --depth 1 origin "$UPGRADE_FROM_REVISION"
  fi
  CANDIDATE_REVISION="$(git -C "$REPO_ROOT" rev-parse HEAD)"
  if [[ -n "$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no)" ]]; then
    echo "Note: the upgrade checks out committed HEAD ($CANDIDATE_REVISION); uncommitted changes are not deployed." >&2
  fi
  DEPLOY_DIR="$(mktemp -d "${TMPDIR:-/tmp}/moonmind-upgrade-4356.XXXXXX")"
  git -C "$REPO_ROOT" worktree add --detach --quiet "$DEPLOY_DIR" "$UPGRADE_FROM_REVISION"
  printf '%s\n' "$PROJECT_NAME" > "$DEPLOY_DIR/.first-run-journey-project"
  # The old release pins quay.io/minio/minio, which is no longer publicly
  # pullable. Substitute the MinIO image the candidate qualifies; the
  # MoonMind services stay on the old release.
  local minio_image
  minio_image="$(compose_candidate_config | python3 -c \
    'import json, sys; print(json.load(sys.stdin)["services"]["minio"]["image"])')"
  mkdir -p "$STATE_DIR"
  printf 'services:\n  minio:\n    image: %s\n' "$minio_image" > "$STATE_DIR/upgrade-source-override.yaml"
  COMPOSE_OVERRIDES=(-f "$STATE_DIR/upgrade-source-override.yaml")
  echo "Upgrade source: $UPGRADE_FROM_REVISION on $UPGRADE_FROM (MinIO $minio_image)."
}

compose_candidate_config() {
  "${COMPOSE_CMD[@]}" --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" \
    --project-directory "$REPO_ROOT" config --format json
}

# Update the deployment directory in place, as an operator's checkout would:
# untracked state (var/, deploy/state) and the named volumes stay.
upgrade_source_to_candidate() {
  git -C "$DEPLOY_DIR" checkout --detach --quiet "$CANDIDATE_REVISION"
  # Hold the real API process until the installed checkpoint survives observer
  # loss. Its ordinary entrypoint and healthcheck then establish readiness.
  local gate="$DEPLOY_DIR/var/first-run-journey/delayed-api.json"
  mkdir -p "$(dirname "$gate")"
  cat > "$gate" <<'EOF'
{"services":{"api":{"command":["sh","-c","while [ ! -f /tmp/moonmind-journey-start ]; do sleep 1; done; exec sh /app/api_service/entrypoint.sh"]}}}
EOF
  COMPOSE_OVERRIDES=(-f "$gate")
  prepare_isolation_override
}

# A local registry supplies the CI-built image to the ordinary pull/apply path,
# just as the existing disposable controller Compose journeys do.
prepare_upgrade_controller_image() {
  UPGRADE_REGISTRY="$PROJECT_NAME-registry"
  docker run -d --name "$UPGRADE_REGISTRY" -p 127.0.0.1::5000 registry:2 >/dev/null
  local address attempt
  address="$(docker port "$UPGRADE_REGISTRY" 5000/tcp)"
  if [[ ! "$address" =~ ^127\.0\.0\.1:[0-9]+$ ]]; then
    echo "Error: the disposable upgrade registry has no loopback binding." >&2
    return 1
  fi
  UPGRADE_CONTROLLER_IMAGE="$address/moonmind:journey"
  docker tag "$CANDIDATE_IMAGE" "$UPGRADE_CONTROLLER_IMAGE"
  for attempt in 1 2 3; do
    if docker push "$UPGRADE_CONTROLLER_IMAGE" 2>&1 | redact; then return 0; fi
    if [[ "$attempt" != 3 ]]; then sleep 1; fi
  done
  return 1
}

# The controller owns the entire candidate installation, including conversion.
converge_upgrade_routing() {
  python3 "$SCRIPT_DIR/single_user_journey_cutover.py" \
    --repo "$DEPLOY_DIR" --project "$PROJECT_NAME" \
    --image "$UPGRADE_CONTROLLER_IMAGE" --revision "$CANDIDATE_REVISION" \
    --api-base "$API_BASE" \
    --receipt-file "$STATE_DIR/routing-cutover.json" \
    -f "$DEPLOY_DIR/docker-compose.yaml" -f "$ISOLATION_OVERRIDE" \
    ${COMPOSE_OVERRIDES[@]+"${COMPOSE_OVERRIDES[@]}"} 2>&1 | redact
}

upgrade_in_place() {
  echo "Upgrading $PROJECT_NAME in place from $UPGRADE_FROM_REVISION to $CANDIDATE_REVISION ($CANDIDATE_IMAGE)..." | redact
  upgrade_source_to_candidate
  prepare_upgrade_controller_image
  export MOONMIND_IMAGE="$UPGRADE_CONTROLLER_IMAGE"
  converge_upgrade_routing
  record_provenance
  record_resource_footprint candidate || echo "Note: candidate resource footprint unavailable." >&2
}

require_conversion_outcome() {
  compose logs --no-color api 2>&1 | redact > "$STATE_DIR/api-after-upgrade.log"
  checks conversion "$1" --api-log "$STATE_DIR/api-after-upgrade.log"
}

# The deployment controller's own update-result check, run against this live
# stack from the deployed checkout's deploy/controller: it observes the API
# with compose ps and reads its startup conversion disposition with compose
# exec, as it does after an update.
require_controller_conversion() {
  local files=(--compose-file "$DEPLOY_DIR/docker-compose.yaml" --compose-file "$ISOLATION_OVERRIDE") item
  for item in ${COMPOSE_OVERRIDES[@]+"${COMPOSE_OVERRIDES[@]}"}; do
    [[ "$item" == "-f" ]] || files+=(--compose-file "$item")
  done
  checks controller_conversion "$1" --repo "$DEPLOY_DIR" --project "$PROJECT_NAME" \
    --expect "$2" "${files[@]}" | tee "$LOG_DIR/$1-controller-conversion.log"
}

restart_workflow_worker() {
  echo "Restarting the workflow worker with work in flight..."
  worker_measurement_phase restart
  local workflow_service
  workflow_service="$(workflow_worker_service)"
  compose restart "$workflow_service" 2>&1 | redact | tail -n 5
  compose up -d --wait --wait-timeout 300 "$workflow_service" 2>&1 | redact | tail -n 5
  worker_measurement_phase post_restart_workload
}

# The provider process is controlled using the same session-driver seam as the
# exact-artifact recovery journey. Admission, host/session transport, compute
# receipts, save/finalization and cleanup remain production-owned. No live
# provider catalog/turn or free-model availability is claimed.
generated_output_journey() {
  local label="$1" override="$STATE_DIR/generated-provider.json"
  python3 - "$override" "$SCRIPT_DIR/single_user_journey_provider.py" "$STATE_DIR" "$PROJECT_NAME" <<'EOF'
import json, sys
from pathlib import Path
output, provider, state, project = sys.argv[1:]
Path(output).write_text(json.dumps({"services": {"temporal-worker-agent-runtime": {
    "environment": {
        "FIRST_RUN_JOURNEY_PROJECT": project,
        "TEMPORAL_WORKER_COMMAND": "python /opt/moonmind-journey/provider.py worker",
    },
    "volumes": [
        {"type": "bind", "source": provider, "target": "/opt/moonmind-journey/provider.py", "read_only": True},
        {"type": "bind", "source": state, "target": "/opt/moonmind-journey/state", "read_only": True},
    ],
}}}))
EOF
  COMPOSE_OVERRIDES+=(-f "$override")
  compose up -d --no-deps --force-recreate --wait --wait-timeout 300 temporal-worker-agent-runtime 2>&1 | redact | tail -n 10
  checks generate "$label" --timeout 600
  # The helper verified the saved archive through the operator API first.
  # Cleanup rechecks the durable binding and removes only its saved workspace.
  compose exec -T temporal-worker-agent-runtime python /opt/moonmind-journey/provider.py \
    cleanup --state-file "/opt/moonmind-journey/state/$label.json" \
    > "$STATE_DIR/$label-generated-cleanup.json"
  checks generated_verify "$label" --cleanup-receipt "$STATE_DIR/$label-generated-cleanup.json"
}

# A scheduled run's detail reports neither its connection nor its full request,
# so read what each saved run was started with from Temporal, inside the API.
require_owned_launches() {
  local label="$1" runs
  runs="$(python3 -c '
import json, sys
state = json.load(open(sys.argv[1]))
works = [state["ownedWork"], *(owner["work"] for owner in state.get("owners", {}).values())]
print(*(run[key] for work in works for run in work["runs"] for key in ("workflowId", "temporalRunId")))
' "$STATE_DIR/$label.json")"
  # shellcheck disable=SC2086 # one argument per workflow or run ID
  compose exec -T api python - $runs < "$SCRIPT_DIR/two_owner_journey_launches.py" \
    > "$STATE_DIR/$label-launches.json" 2> >(redact >&2)
  checks owned_launches "$label" --launches "$STATE_DIR/$label-launches.json"
}

# Start the API through the test-only launcher, so that a request may name its
# owner. Dropping the override restores the normal command.
start_owner_selection() {
  local override="$STATE_DIR/owner-selection.json"
  python3 - "$override" "$SCRIPT_DIR/two_owner_journey_api.py" <<'EOF'
import json, sys
from pathlib import Path
output, launcher = sys.argv[1:]
target = "/opt/moonmind-journey/two_owner_journey_api.py"
Path(output).write_text(json.dumps({"services": {"api": {
    "command": ["python", target],
    "volumes": [{"type": "bind", "source": launcher, "target": target, "read_only": True}],
}}}))
EOF
  COMPOSE_OVERRIDES=(-f "$override")
  replace_api
}

two_owner_journey() {
  local label="$1"
  checks owned_work_retained "$label"
  checks owned_schedule "$label"
  require_owned_launches "$label"
  start_owner_selection
  checks two_owners "$label"
  require_owned_launches "$label"
  browser "$label" owner
  COMPOSE_OVERRIDES=()
  replace_api
  checks owner_selection_off "$label"
}

fresh_journey() {
  local label="$1"
  checks populate "$label"
  checks access "$label"
  local operator_host
  operator_host="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.urlsplit(sys.argv[1]).netloc)' "$API_BASE")"
  # Reuse an existing workload's network and the same checker. No test proxy or
  # additional admission service stands in for the direct-backend boundary.
  local workflow_service
  workflow_service="$(workflow_worker_service)"
  compose exec -T "$workflow_service" python - access_denied \
    --api-base http://api:8000 --operator-host "$operator_host" \
    --state-file /tmp/moonmind-journey-access.json \
    < "$SCRIPT_DIR/single_user_journey_checks.py" 2>&1 | redact \
    | tee "$LOG_DIR/$label-direct-backend.log"
  # MoonLadderStudios/MoonMind#4114: vector-free boundary proof on the
  # candidate instance (fresh installs and the post-upgrade candidate;
  # never on the pre-upgrade old release, which predates retirement).
  checks vector_free "$label"
  browser "$label"
  restart_workflow_worker
  checks access "$label"
  cancel_from_dashboard "$label"
  checks credential "$label"
  checks verify "$label"
  checks release "$label"
  generated_output_journey "$label"
}

if [[ "$MODE" == "fresh" ]]; then
  prepare_disposable_source
  prepare_isolation_override
  export MOONMIND_IMAGE="$CANDIDATE_IMAGE"
  prepare_worker_measurement
  bring_up
  worker_measurement_phase cold_idle
  require_controller_conversion fresh fresh_init
  record_host_network_reach || echo "Note: host network reach unavailable." >&2
  worker_measurement_phase workload
  fresh_journey fresh
  if [[ -n "$WORKER_MEASUREMENT_PID" ]]; then
    compose exec -T api python - --project "$PROJECT_NAME" \
      < "$SCRIPT_DIR/worker_runtime_activity_probe.py" \
      > "$LOG_DIR/worker-runtime-activity-probe.json" 2> >(redact >&2)
    python3 - "$LOG_DIR/worker-runtime-activity-probe.json" <<'EOF'
import json, sys
if json.load(open(sys.argv[1])).get("status") != "completed":
    sys.exit("Error: worker activity probe did not complete.")
EOF
  fi
  worker_measurement_phase warm_idle
  stop_worker_measurement
elif [[ "$MODE" == "controller" ]]; then
  prepare_disposable_source
  prepare_isolation_override without-controller
  export MOONMIND_IMAGE="$CANDIDATE_IMAGE"
  bring_up
  controller_journey controller
elif [[ "$MODE" == "two-owners" ]]; then
  remove_leftovers
  prepare_upgrade_source
  prepare_isolation_override without-controller
  export MOONMIND_IMAGE="$UPGRADE_FROM"
  bring_up 3 source
  checks populate before-upgrade
  cancel_from_dashboard before-upgrade
  checks credential before-upgrade
  checks verify before-upgrade
  checks owned_work before-upgrade
  require_owned_launches before-upgrade
  generated_output_journey before-upgrade

  upgrade_in_place
  require_controller_conversion before-upgrade fresh_init
  checks verify before-upgrade
  checks generated_verify before-upgrade \
    --cleanup-receipt "$STATE_DIR/before-upgrade-generated-cleanup.json"
  two_owner_journey before-upgrade
  checks release before-upgrade
  fresh_journey after-upgrade
else
  prepare_upgrade_source
  prepare_isolation_override
  export MOONMIND_IMAGE="$UPGRADE_FROM"
  # The old release predates #4483: a transient Temporal RESOURCE_EXHAUSTED
  # during release-routing startup restarts its workflow worker group once,
  # and its 30s healthcheck interval can report unhealthy before the restarted
  # workers are observed ready. Wait again rather than fail on a release that
  # recovers on its own; the candidate still gets a single wait.
  bring_up 3 source
  # Work saved by the old release uses the request that release accepts.
  checks populate before-upgrade --pre-upgrade-release
  cancel_from_dashboard before-upgrade
  checks credential before-upgrade --pre-upgrade-release
  checks verify before-upgrade --pre-upgrade-release

  upgrade_in_place
  require_conversion_outcome before-upgrade
  require_controller_conversion before-upgrade eligible_conversion
  checks verify before-upgrade
  browser before-upgrade
  checks release before-upgrade
  # Keep the installed configuration through conversion verification. Later
  # journeys may recreate the API with its normal command; retain the fault
  # override file for the completed operation's diagnostics.
  COMPOSE_OVERRIDES=()
  fresh_journey after-upgrade
fi

JOURNEY_FAILED=0
echo "Single-user $MODE journey passed on $CANDIDATE_IMAGE; evidence in $LOG_DIR." | redact
