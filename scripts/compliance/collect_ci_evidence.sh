#!/usr/bin/env bash
# =============================================================================
# scripts/compliance/collect_ci_evidence.sh - change-management evidence (P5.7)
# (links SOC2 CC8.1 change control to the gates that actually run in this repo:
#  isolation-gate.yml, sast-platform.yml, release-gate.yml, dco.yml)
#
# PURELY OFFLINE by design. Everything here is read from the checkout and the
# local git history - no forge API call is made unless --with-api is passed, and
# even then the report states that the run metadata came from the API rather
# than from the tree. Evidence that cannot be reproduced from the repository is
# evidence an auditor cannot re-derive, so the default path avoids it.
#
# Usage:
#   scripts/compliance/collect_ci_evidence.sh
#   scripts/compliance/collect_ci_evidence.sh --since 2026-09-01
#   scripts/compliance/collect_ci_evidence.sh --with-api    # OPT-IN, hits the forge
#
# Options:
#   --since YYYY-MM-DD   git history window (default: last 90 days)
#   --with-api           additionally query `gh run list` (NETWORK - opt-in)
#   --out DIR / --stdout / --quiet / --strict   (see common.sh)
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./common.sh
. "$HERE/common.sh"

SINCE=""
WITH_API=0
WORKFLOW_DIRS=".github/workflows .gitea/workflows"
GATE_CRITICAL="platform/backend/migrations platform/backend/middleware .github/workflows scripts/backup platform/backend/services/audit.py"

usage() {
    # Prints the header banner only - stopping at its closing rule keeps --help
    # from bleeding into the code beneath it.
    awk '
        NR == 1 { next }
        /^# ={10,}$/ { bars++; if (bars == 2) exit; next }
        /^#/ { sub(/^#[ ]?/, ""); print; next }
    ' "${BASH_SOURCE[0]}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --since)   SINCE="${2:?--since requires a value}"; shift 2 ;;
        --with-api) WITH_API=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *)
            if comp_common_flag "$@"; then shift "$COMP_SHIFT"; else
                comp_fail "unknown option: $1 (see --help)"
            fi
            ;;
    esac
done

if [ -z "$SINCE" ]; then
    SINCE="$(date -u -v-90d '+%Y-%m-%d' 2>/dev/null || date -u -d '90 days ago' '+%Y-%m-%d')"
fi
case "$SINCE" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
    *) comp_fail "--since must be YYYY-MM-DD" ;;
esac

# Immediate children of the top-level `on:` key (depth 2 only), so nested
# `inputs:`/`steps:` payloads never pollute the trigger list.
trigger_list() {
    awk '
        /^on:[[:space:]]*$/ { inblock = 1; next }
        inblock && /^[^[:space:]#]/ { inblock = 0 }
        inblock && /^  [A-Za-z_]+:/ {
            line = $0
            sub(/^  /, "", line)
            sub(/:.*$/, "", line)
            printf "%s,", line
        }
    ' "$1" | sed 's/,$//'
}

comp_start "collect-ci-evidence"

comp_report_header \
    "Change-management / CI gate evidence" \
    "Criteria addressed: CC8.1 change authorisation and testing, CC7.1 detection, CC4.1 oversight. Collected from the TREE and local git history only."

# ------------------------------------------------------ workflow inventory ---
comp_section "1. Workflow inventory (parsed from the checkout)"
printf 'Textual parse of the YAML - sufficient for an inventor, NOT a validator.\n' >>"$COMP_TMP"
printf 'Job graphs and expressions are interpreted by the runner, not by grep.\n\n' >>"$COMP_TMP"
printf '| Workflow | Name | Trigger hints | Jobs | Gate signals |\n|---|---|---|---|---|\n' >>"$COMP_TMP"

found_workflows=0
for dir in $WORKFLOW_DIRS; do
    [ -d "$REPO_ROOT/$dir" ] || continue
    for wf in "$REPO_ROOT/$dir"/*.yml "$REPO_ROOT/$dir"/*.yaml; do
        [ -f "$wf" ] || continue
        found_workflows=$((found_workflows + 1))
        rel="${wf#$REPO_ROOT/}"
        wf_name="$(grep -m1 '^name:' "$wf" | sed 's/^name:[[:space:]]*//' || printf '-')"
        triggers="$(trigger_list "$wf")"
        [ -n "$triggers" ] || triggers="-"
        jobs="$(awk '/^jobs:/{flag=1;next} /^[^[:space:]#]/{flag=0} flag && /^  [A-Za-z0-9_-]+:/{c++} END{print c+0}' "$wf")"
        signals=""
        for kw in isolation bandit semgrep gitleaks trufflehog mypy ruff dco bundle smoke egress sbom syft; do
            if grep -qi -- "$kw" "$wf"; then signals="$signals $kw"; fi
        done
        [ -n "$signals" ] || signals="-"
        printf '| `%s` | %s | %s | %s |%s |\n' "$rel" "$wf_name" "$triggers" "$jobs" "$signals" >>"$COMP_TMP"
    done
done
printf '\n' >>"$COMP_TMP"
if [ "$found_workflows" -eq 0 ]; then
    comp_gap "no workflow files found in $WORKFLOW_DIRS"
fi

# -------------------------------------------- declared expectations ---------
comp_section "2. Declared expectations embedded in the gates"
iso="$REPO_ROOT/.github/workflows/isolation-gate.yml"
if [ -f "$iso" ]; then
    printf 'From `%s` (merge gate for tenant separation, F8.3):\n\n' ".github/workflows/isolation-gate.yml" >>"$COMP_TMP"
    tally="$(grep -E '^[#[:space:]]*[0-9]+ passed' "$iso" | sed 's/^[#[:space:]]*//' | head -n 4)"
    if [ -n "$tally" ]; then
        printf '```\n%s\n```\n\n' "$tally" >>"$COMP_TMP"
    else
        printf '_No tally block found - the contract comment may have been removed._\n\n' >>"$COMP_TMP"
        comp_gap "isolation-gate tally contract not found in the workflow"
    fi
    iso_tests="$REPO_ROOT/platform/backend/tests/isolation"
    if [ -d "$iso_tests" ]; then
        printf 'Suite files: `%s` (%s modules).\n\n' "platform/backend/tests/isolation" \
            "$(ls "$iso_tests"/test_*.py 2>/dev/null | wc -l | tr -d ' ')" >>"$COMP_TMP"
    fi
else
    printf '**MISSING:** `.github/workflows/isolation-gate.yml` - the isolation merge gate is absent.\n\n' >>"$COMP_TMP"
    comp_gap "isolation-gate.yml missing"
fi

sast_wf="$REPO_ROOT/.github/workflows/sast-platform.yml"
if [ -f "$sast_wf" ]; then
    tools=""
    for tool in Ruff Bandit Semgrep Mypy Flake8 Gitleaks TruffleHog Syft Grype; do
        grep -q "Run $tool" "$sast_wf" && tools="$tools, $tool"
    done
    tools="${tools#, }"
    printf 'Static analysis wired into `%s`: %s\n\n' ".github/workflows/sast-platform.yml" "${tools:-(none detected)}" >>"$COMP_TMP"
else
    printf '**MISSING:** `.github/workflows/sast-platform.yml`.\n\n' >>"$COMP_TMP"
    comp_gap "sast-platform.yml missing"
fi

rel_wf="$REPO_ROOT/.github/workflows/release-gate.yml"
if [ -f "$rel_wf" ]; then
    printf 'Release gate (F9.10) jobs: ' >>"$COMP_TMP"
    awk '/^jobs:/{flag=1;next} /^[^[:space:]#]/{flag=0} flag && /^  [A-Za-z0-9_-]+:/{gsub(/:/,""); gsub(/^  /,""); printf "`%s` ", $0}' "$rel_wf" >>"$COMP_TMP"
    printf '\n\nSee `platform/docs/RELEASE-GATE.md` for the containment ladder it asserts.\n\n' >>"$COMP_TMP"
else
    printf '**MISSING:** `.github/workflows/release-gate.yml` (F9.10 release gate).\n\n' >>"$COMP_TMP"
    comp_gap "release-gate.yml missing"
fi

comp_section "3. Scanner configuration inventory"
printf '| Configuration | Present | Bytes |\n|---|---|---|\n' >>"$COMP_TMP"
for cfg in .sast/ruff.toml .sast/bandit.toml .sast/semgrep.yml .sast/gitleaks.toml .sast/mypy.ini .sast/Dockerfile .sast/sast-parse.py; do
    if [ -f "$REPO_ROOT/$cfg" ]; then
        printf '| `%s` | yes | %s |\n' "$cfg" "$(wc -c <"$REPO_ROOT/$cfg" | tr -d ' ')" >>"$COMP_TMP"
    else
        printf '| `%s` | **NO** | - |\n' "$cfg" >>"$COMP_TMP"
        comp_gap "scanner configuration missing: $cfg"
    fi
done
printf '\n' >>"$COMP_TMP"

# ------------------------------------------------- git change-management -----
comp_section "4. Change-control traceability (local git history since $SINCE)"
total_commits="$(git -C "$REPO_ROOT" log --since="$SINCE" --oneline 2>/dev/null | wc -l | tr -d ' ')"
kanban_commits="$(git -C "$REPO_ROOT" log --since="$SINCE" --grep='Kanban:' --oneline 2>/dev/null | wc -l | tr -d ' ')"
signed_commits="$(git -C "$REPO_ROOT" log --since="$SINCE" --pretty='%G?' 2>/dev/null | grep -cv '^N$' || true)"
printf '| Measure | Value |\n|---|---|\n' >>"$COMP_TMP"
comp_kv_row "Commits in window" "$total_commits"
comp_kv_row "Commits carrying a Kanban card trailer" "$kanban_commits"
comp_kv_row "Cryptographically signed commits" "$signed_commits"
printf '\n' >>"$COMP_TMP"
if [ "$signed_commits" = "0" ]; then
    printf 'Unsigned history: authorship is asserted by the forge account, not by a key.\n' >>"$COMP_TMP"
    printf 'CC8.1 tolerates this ONLY if the forge enforces identity - capture that setting.\n\n' >>"$COMP_TMP"
    comp_gap "no signed commits in window - authorship rests on forge accounts"
fi

comp_section "4a. Commits touching gate-critical paths"
crit_hits="$(git -C "$REPO_ROOT" log --since="$SINCE" --name-only --pretty=format: 2>/dev/null \
    | sort -u | grep -E "$(printf '%s' "$GATE_CRITICAL" | tr ' ' '|')$" | head -n 25 || true)"
if [ -n "$crit_hits" ]; then
    printf '```\n%s\n```\n\n' "$crit_hits" >>"$COMP_TMP"
else
    printf '_None in this window._\n\n' >>"$COMP_TMP"
fi

recent="$(git -C "$REPO_ROOT" log --since="$SINCE" --pretty='- `%h` %ad %s' --date=short 2>/dev/null | head -n 25 || true)"
comp_section "4b. Most recent commits (newest first, capped at 25)"
printf '```\n%s\n```\n\n' "${recent:-(none)}" >>"$COMP_TMP"

# --------------------------------------------------------- absences ---------
comp_section "5. Controls with no artefact in this repository"
printf '| Artefact looked for | Found | Consequence |\n|---|---|---|\n' >>"$COMP_TMP"
check_absent() {
    local path="$1" consequence="$2" found="yes"
    case "$path" in
        */*) [ -e "$REPO_ROOT/$path" ] || found="no" ;;
    esac
    if [ "$found" = "no" ]; then
        printf '| `%s` | **NO** | %s |\n' "$path" "$consequence" >>"$COMP_TMP"
        comp_gap "missing artefact: $path"
    else
        printf '| `%s` | yes | - |\n' "$path" >>"$COMP_TMP"
    fi
}
check_absent ".github/CODEOWNERS" "no enforced reviewer identity per path; authorship rests on forge settings"
check_absent ".github/pull_request_template.md" "no standing change-description prompt"
check_absent ".github/dependabot.yml" "dependency CVE notification is manual, not automated"
check_absent "docs/RISK-REGISTER.md" "risk assessment lives outside the repository"
printf '\nForge-side settings (branch protection, required reviews, signed-commit enforcement) are NOT\nobservable from a clone. Capture them from the provider UI/API and attach them\nmanually - see GAP-CM-* in `docs/SOC2-CONTROLS.md`.\n\n' >>"$COMP_TMP"

if [ "$WITH_API" -eq 1 ]; then
    comp_section "6. Forge run metadata (OPT-IN, NETWORK)"
    if command -v gh >/dev/null 2>&1; then
        runs="$(cd "$REPO_ROOT" && gh run list --limit 25 2>/dev/null || true)"
        if [ -n "$runs" ]; then
            printf '```\n%s\n```\n\n' "$runs" >>"$COMP_TMP"
        else
            printf '`gh run list` returned nothing (authentication or network). Leg recorded as FAILED.\n\n' >>"$COMP_TMP"
            comp_warn "forge API leg unavailable"
        fi
    else
        printf '`gh` is not installed - leg skipped.\n\n' >>"$COMP_TMP"
        comp_warn "gh CLI absent; forge metadata unevidenced"
    fi
else
    comp_section "6. Forge run metadata"
    printf 'Skipped: pass `--with-api` to query the forge. Offline runs cannot prove that a workflow\nactually EXECUTED - they prove only that the gate is DECLARED in the tree. Pair\nthis artefact with exported run URLs/screenshots for the audit period.\n\n' >>"$COMP_TMP"
fi

comp_section "7. Verdict"
STATUS="PARTIAL"
SUMMARY="gate declarations inventoried offline; execution proof and forge settings still manual"
cat >>"$COMP_TMP" <<'V'
This artefact evidences that the gates EXIST and what they declare. It does not
evidence that they RAN for a given change - that pairing (commit <-> workflow run
URL) is assembled manually today. Tracked as **GAP-CM-1..3** in
[`docs/SOC2-CONTROLS.md`](../../docs/SOC2-CONTROLS.md).
V
printf '\n**STATUS=%s** - %s\n' "$STATUS" "$SUMMARY" >>"$COMP_TMP"

if [ "$COMP_OUT_STDOUT" -eq 1 ]; then cat "$COMP_RUN_DIR/${COMP_SLUG}.md"; fi

comp_end "md" "$STATUS" "$SUMMARY"
