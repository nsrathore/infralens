#!/usr/bin/env bash
# One night of the benchmark: sandbox up, the night's trial of every scenario on both servers (ungraded), down.
#
#   scripts/bench-night.sh 1 new      --set v1   # night 1: --trials 1 --max-usd 6, starts a results folder
#   scripts/bench-night.sh 2 <folder> --set v1   # night 2: --trials 2 --max-usd 11 --resume <folder>
#   scripts/bench-night.sh 3 <folder> --set v1   # night 3: --trials 3 --max-usd 16 --resume <folder>
#
# Night N runs trials 1..N with --resume, so only the new trial is injected; rerunning a night the morning after
# retries its injection_failed and run_error results. The cap counts every night in the folder. The sandbox is
# destroyed on every exit, including failures and Ctrl-C, and the script checks that it is gone.
# Grade afterwards, once:  uv run infralens-eval regrade <folder> --max-usd 7
# Env: BENCH_MAX_USD overrides the night's cap; AWS_PROFILE (admin).
set -uo pipefail

night="${1:?usage: bench-night.sh NIGHT new|FOLDER [scenario ids...]}"
folder="${2:?usage: bench-night.sh NIGHT new|FOLDER [scenario ids...]}"
shift 2
repo="$(cd "$(dirname "$0")/.." && pwd)"
case "$night" in
  1) default_cap=6 ;;
  2) default_cap=11 ;;
  3) default_cap=16 ;;
  *) echo "NIGHT must be 1, 2 or 3 (got $night)" >&2; exit 2 ;;
esac
max_usd="${BENCH_MAX_USD:-$default_cap}"
export AWS_PROFILE="${AWS_PROFILE:-admin}" AWS_REGION="${AWS_REGION:-us-east-2}"
mkdir -p "$repo/eval/results"
log_file="$repo/eval/results/bench-night-$night-$(date -u +%Y%m%dT%H%M%SZ).log"
log() { echo "[$(date -u +%H:%M:%SZ)] $*" | tee -a "$log_file"; }

# The results must be tied to the code that made them: refuse to run from uncommitted changes.
version="$(git -C "$repo" describe --tags --always --dirty)"
if [[ "$version" == *-dirty ]]; then
  echo "Refusing: the working tree has uncommitted changes ($version). Commit or stash them first." >&2
  exit 2
fi
[[ "$version" == bench-* ]] || log "WARNING: running from $version, not a bench-* tag"

# Keep the Mac awake for as long as this script runs (display sleep is fine; closing the lid is not).
caffeinate -i -w $$ &

teardown() {
  log "teardown"
  "$repo/scripts/sandbox-down.sh" 2>&1 | grep -E "Destroy complete|Error|Sandbox destroyed" | tee -a "$log_file"
  local left cluster
  left="$(terraform -chdir="$repo/infra/sandbox" state list 2>/dev/null | wc -l | tr -d ' ')"
  cluster="$(aws ecs describe-clusters --clusters infralens-sandbox --query 'clusters[0].status' --output text 2>/dev/null)"
  log "after teardown: $left resources in state, cluster $cluster"
  [[ "$left" == 0 ]] || log "WARNING: the sandbox is NOT fully destroyed; run scripts/sandbox-down.sh by hand"
}
trap teardown EXIT

log "night $night: --trials $night, version $version, cap \$$max_usd across all nights, folder $folder"
log "building the Release server from $version"
dotnet build "$repo/src/InfraLens.Server" -c Release 2>&1 | grep -E "error|Error\(s\)" | tee -a "$log_file"
[[ "${PIPESTATUS[0]}" == 0 ]] || { log "build failed"; exit 1; }

log "sandbox up"
"$repo/scripts/sandbox-up.sh" 2>&1 | grep -E "Apply complete|Error|Sandbox up" | tee -a "$log_file"
[[ "${PIPESTATUS[0]}" == 0 ]] || { log "sandbox-up failed"; exit 1; }

resume=()
[[ "$folder" == new ]] || resume=(--resume "$folder")
cd "$repo/eval" || exit 1
uv run infralens-eval run "$@" --servers infralens,aws --trials "$night" \
  --no-grade --max-usd "$max_usd" ${resume[@]+"${resume[@]}"} 2>&1 | tee -a "$log_file"
status="${PIPESTATUS[0]}"
log "run exited $status"
grep -E "Results in" "$log_file" | tail -1
exit "$status"
