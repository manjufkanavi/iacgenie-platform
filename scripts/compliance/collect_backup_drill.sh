#!/usr/bin/env bash
# =============================================================================
# scripts/compliance/collect_backup_drill.sh - backup/DR drill evidence (P5.7)
# (depends on F9.7 backup tooling + docs/RUNBOOK-backup-dr.md, F9.6 upgrades)
#
# VERIFIES THE DRILL RECORD, it does not PERFORM a drill. An auditor asks "when
# did you last prove a restore works?" - the honest answer lives in the drill log
# of docs/RUNBOOK-backup-dr.md §9 plus the measured-performance table in §7. This
# collector reads both, checks that the machinery the drill relies on actually
# exists and is executable, and turns whatever it finds into a dated artefact.
#
# Usage:
#   scripts/compliance/collect_backup_drill.sh
#   scripts/compliance/collect_backup_drill.sh --strict   # exit 1 while GAPs stand
#
# Options:
#   --runbook PATH   alternate runbook (default docs/RUNBOOK-backup-dr.md)
#   --out DIR / --stdout / --quiet / --strict   (see common.sh)
#
# Exit status: 0 when the checklist was collected (whatever it concluded),
# 1 under --strict when any item is a GAP or the drill log is empty.
# OFFLINE: filesystem inspection only. Timer ENABLEMENT on a live host is not
# observable from a clone and is reported as such rather than assumed.
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./common.sh
. "$HERE/common.sh"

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
        --runbook) RUNBOOK_DR="${2:?--runbook requires a path}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *)
            if comp_common_flag "$@"; then shift "$COMP_SHIFT"; else
                comp_fail "unknown option: $1 (see --help)"
            fi
            ;;
    esac
done

# Lists the immediate children of the top-level `on:` key - nesting depth 2 only,
# so `inputs:` payloads and `schedule:` bodies never pollute the trigger list.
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

comp_start "collect-backup-drill"

PASS_COUNT=0
GAP_COUNT=0
item_ok()   { PASS_COUNT=$((PASS_COUNT + 1)); printf '| %s | ✅ present | %s |\n' "$1" "$2" >>"$COMP_TMP"; }
item_gap()  { GAP_COUNT=$((GAP_COUNT + 1));  printf '| %s | ❌ **GAP** | %s |\n' "$1" "$2" >>"$COMP_TMP"; comp_gap "$1"; }
item_part() { printf '| %s | ⚠️ partial | %s |\n' "$1" "$2" >>"$COMP_TMP"; }

comp_report_header \
    "Backup / disaster-recovery drill evidence" \
    "Criteria addressed: A1.2 (recovery of essential data), CC7.4/CC7.5 (incident response, recovery from disruption)."

comp_section "1. Machinery the drill depends on"
printf '| Component | State | Note |\n|---|---|---|\n' >>"$COMP_TMP"

check_file() {
    local rel="$1" note="$2" want_exec="${3:-}"
    if [ ! -e "$REPO_ROOT/$rel" ]; then
        item_gap "$rel" "$note"
        return
    fi
    if [ "$want_exec" = "exec" ] && [ ! -x "$REPO_ROOT/$rel" ]; then
        item_part "$rel" "$note - NOT executable (chmod +x missing)"
        return
    fi
    item_ok "$rel" "$note"
}

check_file "scripts/backup/pg_backup.sh"       "pg_dump -Fc producer (F9.7)"      exec
check_file "scripts/backup/restore.sh"         "restore + row-count equality check" exec
check_file "scripts/backup/mc_mirror_minio.sh" "MinIO/object mirror"               exec
check_file "scripts/backup/pgbackrest.conf.example" "pgBackRest reference config"
check_file "infra/scripts/backup_verification.sh" "post-backup verification"       exec
check_file "infra/scripts/backup_openbao.py"   "OpenBao raft snapshot export"
check_file "docs/RUNBOOK-backup-dr.md"         "cadence, RPO/RZO, drill procedure"
check_file "docs/RUNBOOK-upgrades.md"          "pre-upgrade dump ordering (F9.6)"
check_file "docs/VERSION-COMPAT.md"            "schema/version compatibility grid"

for unit in iacgenie-pg-backup.timer iacgenie-minio-mirror.timer iacgenie-backup-verify.timer; do
    check_file "scripts/backup/systemd/$unit" "scheduler unit template"
done
printf '\nThe units are TEMPLATES in the repo. Whether they are enabled on a host is a fact about\nthat host (`systemctl is-enabled`), not about this checkout - capture it during the\ndrill and paste the output into the log entry.\n\n' >>"$COMP_TMP"

comp_section "2. Runbook sections that carry the control"
printf '| Section | State | Note |\n|---|---|---|\n' >>"$COMP_TMP"
if [ -f "$RUNBOOK_DR" ]; then
    for sec in "Cadence" "RPO / RZO targets" "Measured performance" "Quarterly restore drill" "Drill log" "Escalation"; do
        if grep -q "^## .*${sec}" "$RUNBOOK_DR"; then
            item_ok "§${sec}" "documented"
        else
            item_gap "§${sec}" "section missing from the runbook"
        fi
    done
else
    item_gap "$RUNBOOK_DR" "runbook absent - no documented recovery procedure"
fi
printf '\n' >>"$COMP_TMP"

comp_section "3. Drill log (§9) - the record an auditor will read"
DRILLS_RECORDED=0
LAST_RESULT="(none)"
if [ -f "$RUNBOOK_DR" ]; then
    log_block="$(awk '/^## 9\. Drill log/{flag=1;next} /^## /{flag=0} flag' "$RUNBOOK_DR")"
    rows="$(printf '%s\n' "$log_block" | awk '/^\|/ && $0 !~ /^\|[ :|-]*-/ && $0 !~ /^\| Quarter/') "
    # Placeholder rows are ADMISSIONS, not data: drop them by CONTENT so the
    # detector cannot be fooled by punctuation differences in the template.
    real_rows="$(printf '%s\n' "$rows" | awk 'NF && index($0, "none yet") == 0 && index($0, "awaiting first drill") == 0')" 
    if [ -n "$real_rows" ]; then
        DRILLS_RECORDED="$(printf '%s\n' "$real_rows" | wc -l | tr -d ' ')"
        LAST_RESULT="$(printf '%s\n' "$real_rows" | head -n 1 | awk -F'|' '{gsub(/^[ \t]+|[ \t]+$/,"",$11); print $11}')"
        printf '```\n%s\n```\n\n' "$real_rows" >>"$COMP_TMP"
        item_ok "recorded drills" "$DRILLS_RECORDED entr(ies); latest result: $LAST_RESULT"
        case "$LAST_RESULT" in
            *PASS*) : ;;
            *) item_part "latest drill result" "\"$LAST_RESULT\" is not a clean PASS - read the findings before claiming A1.2" ;;
        esac
    else
        item_gap "recorded drills" "log holds only the placeholder row - NO restore has been proven"
    fi

    perf="$(awk '/^## 7\. Measured performance/{flag=1;next} /^## /{flag=0} flag' "$RUNBOOK_DR" | grep -c '_not measured_\|_not exercised_' || true)"
    if [ "${perf:-0}" -gt 0 ]; then
        item_gap "measured performance (§7)" "$perf metric(s) still unmeasured - RPO/RZO attainment is a promise, not a result"
    else
        item_ok "measured performance (§7)" "populated"
    fi
else
    printf '_Runbook unreadable._\n\n' >>"$COMP_TMP"
fi

comp_section "4. Scheduling and execution proof"
printf '| Question | Answer from this checkout |\n|---|---|\n' >>"$COMP_TMP"
bw=".github/workflows/backup.yml"
gw=".gitea/workflows/backup.yml"
if [ -f "$REPO_ROOT/$bw" ]; then
    trig="$(trigger_list "$REPO_ROOT/$bw")"
    printf '| GitHub backup workflow | `%s` triggered by: %s |\n' "$bw" "$trig" >>"$COMP_TMP"
fi
if [ -f "$REPO_ROOT/$gw" ]; then
    trig="$(trigger_list "$REPO_ROOT/$gw")"
    printf '| Gitea backup workflow | `%s` triggered by: %s |\n' "$gw" "$trig" >>"$COMP_TMP"
else
    item_gap ".gitea/workflows/backup.yml" "no scheduled backup runner mirrored in-tree"
fi
printf '| Last successful backup artefact | not observable offline - list $BACKUP_DIR on the host |\n' >>"$COMP_TMP"
printf '| Offsite replication state | not observable offline - see RUNBOOK §5/§6 |\n\n' >>"$COMP_TMP"

comp_section "5. Verdict"
if [ "$DRILLS_RECORDED" -eq 0 ]; then
    STATUS="GAP"
    SUMMARY="no restore drill recorded - A1.2 unevidenced"
    cat >>"$COMP_TMP" <<'V'
Tooling exists and is executable, but an untested backup is a hypothesis. Perform
the §8 drill, write the §9 entry, fill §7 measurements, then re-run this
collector: the artefact it produces is the evidence for A1.2.
V
elif [ "$GAP_COUNT" -gt 0 ]; then
    STATUS="PARTIAL"
    SUMMARY="$DRILLS_RECORDED drill(s) logged, $GAP_COUNT open item(s)"
else
    STATUS="OK"
    SUMMARY="$DRILLS_RECORDED drill(s) logged, checklist clean"
fi
printf '\n**STATUS=%s** - %s\n(checklist: %s present, %s gap(s))\n' "$STATUS" "$SUMMARY" "$PASS_COUNT" "$GAP_COUNT" >>"$COMP_TMP"

if [ "$COMP_OUT_STDOUT" -eq 1 ]; then cat "$COMP_RUN_DIR/${COMP_SLUG}.md"; fi

comp_end "md" "$STATUS" "$SUMMARY"
