#!/usr/bin/env bash
# Run one reproducible Codex trial with a detached controller and a separate product.
set -euo pipefail
umask 077

fail() { printf 'Stopped. %s\n' "$*" >&2; exit 2; }
usage() {
    echo 'Usage: bash pinned.sh REPO CONTROLLER_SHA PRODUCT PRODUCT_SHA [--start]'
    echo 'Requires CODEX_HOME, Python 3.15, Codex CLI 0.180.0 and rootless Podman.'
    echo 'Default: run preflight only. --start: one trial, 20 calls, 450000 tokens, private merge.'
}

if [[ ${1:-} == --help ]]; then usage; exit 0; fi
if (( $# < 4 || $# > 5 )) || [[ $# == 5 && $5 != --start ]]; then
    usage >&2
    exit 2
fi
(( EUID != 0 )) || fail "Run as your regular WSL user."
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
unset PYTHON PYTHONHOME PYTHONPATH
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0
repo=$(realpath -e -- "$1")
rev=$2
product=$(realpath -e -- "$3")
base=$4
[[ $rev =~ ^[0-9a-f]{40}$ && $base =~ ^[0-9a-f]{40}$ ]] || fail "Both revisions must be full commit IDs."
[[ $(git -C "$repo" rev-parse --verify "$rev^{commit}") == "$rev" ]] || fail "Missing controller commit."
[[ $(git -C "$product" rev-parse --verify "$base^{commit}") == "$base" ]] || fail "Missing product commit."
[[ $(git hash-object --no-filters -- "$0") == "$(git -C "$repo" rev-parse "$rev:scripts/history_trials/pinned.sh")" ]] ||
    fail "Use the launcher from the selected controller commit."
[[ ${CODEX_HOME:-} == /* && -d $CODEX_HOME ]] || fail "Set CODEX_HOME to an authenticated profile."
export PATH="$HOME/.local/bin:$PATH"
py=$(type -P python3.15 || uv python find --no-python-downloads 3.15)
[[ $py == /* && -x $py ]] || fail "Python 3.15 is required."
"$py" -IBS -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3,15) and sys.version_info.releaselevel == "final" else 1)' ||
    fail "A stable Python 3.15 is required."
export PYTHON="$py"
if [[ -n ${CODEX_BIN:-} ]]; then
    [[ $CODEX_BIN == /* && -x $CODEX_BIN/codex ]] || fail "CODEX_BIN must be the directory containing codex."
    export PATH="$CODEX_BIN:$PATH"
fi
[[ $(codex --version) == 'codex-cli 0.180.0' ]] || fail "Select Codex CLI 0.180.0 with CODEX_BIN."
printf 'Controller %s | product %s\n' "$rev" "$base"
"$py" --version
codex --version
codex login status </dev/null
lock="$HOME/.local/state/agentctl-trials"
mkdir -p "$lock"
exec 9<"$lock"
flock -n 9 || fail "Another trial launcher is active."
work=$(mktemp -d "$HOME/agentctl-review.XXXXXXXX")
mkdir "$work/bin"
ln -s "$py" "$work/bin/python3"
export PATH="$work/bin:$PATH"
git init -q --template= -b lab "$work/controller"
cd "$work/controller"
git -c protocol.allow=never -c protocol.file.allow=always fetch -q --no-tags --no-recurse-submodules --depth=1 "$repo" "$rev"
git checkout -q --detach "$rev"
[[ $(git rev-parse HEAD) == "$rev" && -z $(git status --porcelain) ]] || fail "Unexpected controller checkout."
echo "Controller $PWD"
echo "Log $work/progress.log"
./scripts/agentctl self-test </dev/null
echo "Offline regressions | ledger consistency, receipt timing, proof, repair evidence and capacity"
"$py" -IBS -c '
import sys, unittest
from pathlib import Path
root = Path.cwd()
sys.path[:0] = [str(root), str(root / "tests")]
unittest.main(module=None)
' test_codex_events test_history_trial_visibility test_project_visibility test_project_proof_capacity \
  test_project_review_windows test_project_guard_coordination.ReviewBindings \
  test_production_witnesses.WitnessContracts test_history_trial_progress.TrialEfficiency test_history_trial_progress.TrialCheckout \
  test_history_trial_ledger test_project_history_ledger test_project_repair_dependencies \
  test_project_repair_margin test_project_repair_reads test_project_test_preflight \
  test_project_fresh_consult.FreshDeveloper.test_rejected_chief_guided_return_cannot_repeat_on_resume \
  test_project_evidence.IsolatedChecks.test_guard_lost_during_commit_creation_prevents_the_ref_update \
  test_candidate_receipts test_production_checks test_production_witnesses.WitnessDelivery \
  test_project_checks.ProjectChecks.test_two_repairs_same_criterion_reproduce_and_retain_both_proofs </dev/null
image=$("$py" -BS -c 'from agent_runtime.project import DEFAULT_IMAGE; print(DEFAULT_IMAGE)')
podman image exists "$image" || podman pull "$image" </dev/null
args=(--source "$product" --base "$base" --attempts 1 --calls 20 --tokens 450000)
if (( $# == 5 )); then args+=(--start --allow-private-merge); fi
rc=0
"$py" -u -IBS scripts/history_trials/run.py "${args[@]}" </dev/null 2>&1 | tee "$work/progress.log" || rc=$?
read -r label session rest < "$work/progress.log" || true
if [[ ${label:-} == Session && ${session%/*} == "$HOME" &&
      ${session##*/} =~ ^agentctl-trials\.[[:alnum:]_-]+$ && -f $session/results.json ]]; then
    export XDG_STATE_HOME="$session/state"
    for check in status 'context --summary' usage; do
        read -ra action <<< "$check"
        ./scripts/agentctl "${action[@]}" --product "$session/product-1" 2>&1 |
            tee -a "$work/progress.log" || echo "Diagnostic unavailable: $check" >&2
    done
    echo "Results $session/results.json"
fi
echo "Log $work/progress.log"
exit "$rc"
