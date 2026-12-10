#!/usr/bin/env bash
# =============================================================================
# scripts/compliance/collect_audit_export.sh - SOC2 audit-trail export (P5.7)
# (depends on F8.8: services/audit.py choke point + migration 044 org_id)
#
# Exports a DATE-RANGED slice of `audit_logs` for the auditor's sampling window.
# Columns mirror AUDIT_COLUMNS in platform/backend/services/audit.py, so the
# export and the live trail cannot disagree about what an event consists of:
#
#   id, user_id, org_id, action, resource_type, resource_id, details,
#   ip_address, user_agent, created_at
#
# Usage:
#   scripts/compliance/collect_audit_export.sh --since 2026-11-01 --until 2026-12-01
#   scripts/compliance/collect_audit_export.sh --org demo-co --format csv
#   scripts/compliance/collect_audit_export.sh --format json --details --limit 5000
#
# Options:
#   --since YYYY-MM-DD   inclusive lower bound on created_at (default: none)
#   --until YYYY-MM-DD   exclusive upper bound on created_at (default: now)
#   --org SLUG_OR_UUID   restrict to one organisation
#   --action SUBSTR      filter with action ILIKE '%SUBSTR%'
#   --limit N            maximum rows exported (default 500, capped at 5000)
#   --details            include the details JSON column (larger artefact)
#   --format md|csv|json rendering (default md)
#   --out DIR / --stdout / --quiet / --strict    (see common.sh)
#
# HONESTY NOTES baked into every artefact:
#   * rows with `org_id IS NULL` are pre-F8.8 legacy and are counted SEPARATELY
#     - they are invisible to org-scoped readers by the documented rule;
#   * the export is a SNAPSHOT. Nothing here proves immutability:
#     routers/audit_logs.py still mounts a DELETE route and no retention purge
#     exists. Those are GAPs in docs/SOC2-CONTROLS.md, not this script's job.
#
# OFFLINE: local dev database only (native psql, else compose container).
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./common.sh
. "$HERE/common.sh"

SINCE=""
UNTIL=""
ORG_FILTER=""
ACTION_FILTER=""
LIMIT=500
FORMAT="md"
WANT_DETAILS=0
CAP=5000

usage() {
    # Prints the header banner only - stopping at its closing rule keeps --help
    # from bleeding into the code beneath it.
    awk '
        NR == 1 { next }
        /^# ={10,}$/ { bars++; if (bars == 2) exit; next }
        /^#/ { sub(/^#[ ]?/, ""); print; next }
    ' "${BASH_SOURCE[0]}"
}

valid_date() {
    case "$1" in
        [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) return 0 ;;
        *) return 1 ;;
    esac
}

while [ $# -gt 0 ]; do
    case "$1" in
        --since)   SINCE="${2:?--since requires a value}"; shift 2 ;;
        --until)   UNTIL="${2:?--until requires a value}"; shift 2 ;;
        --org)     ORG_FILTER="${2:?--org requires a value}"; shift 2 ;;
        --action)  ACTION_FILTER="${2:?--action requires a value}"; shift 2 ;;
        --limit)   LIMIT="${2:?--limit requires a value}"; shift 2 ;;
        --details) WANT_DETAILS=1; shift ;;
        --format)  FORMAT="${2:?--format requires a value}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *)
            if comp_common_flag "$@"; then shift "$COMP_SHIFT"; else
                comp_fail "unknown option: $1 (see --help)"
            fi
            ;;
    esac
done

[ -z "$SINCE" ] || valid_date "$SINCE" || comp_fail "--since must be YYYY-MM-DD"
[ -z "$UNTIL" ] || valid_date "$UNTIL" || comp_fail "--until must be YYYY-MM-DD"
case "$LIMIT" in ''|*[!0-9]*) comp_fail "--limit must be an integer" ;; esac
[ "$LIMIT" -ge 1 ] && [ "$LIMIT" -le "$CAP" ] || comp_fail "--limit must be 1..$CAP"
case "$FORMAT" in
    md|csv|json) ;;
    *) comp_fail "--format must be one of md|csv|json" ;;
esac

comp_start "collect-audit-export"
BODY_TMP="$(mktemp "${TMPDIR:-/tmp}/soc2-audit-body-XXXXXX")"
trap 'rm -f "$BODY_TMP"' EXIT INT TERM

# Filter literals are WHITELISTED, never escaped-and-hoped-for: audit rows carry
# attacker-influenced strings and this collector must not become an injection
# vector into its own evidence.
WHERE="WHERE 1=1"
if [ -n "$SINCE" ]; then WHERE="$WHERE AND created_at >= TIMESTAMPTZ '${SINCE}'"; fi
if [ -n "$UNTIL" ]; then WHERE="$WHERE AND created_at <  TIMESTAMPTZ '${UNTIL}'"; fi
if [ -n "$ACTION_FILTER" ]; then
    SAFE_ACTION="$(printf '%s' "$ACTION_FILTER" | tr -dc 'A-Za-z0-9_.:/%-')"
    [ -n "$SAFE_ACTION" ] || comp_fail "--action contains unusable characters"
    WHERE="$WHERE AND action ILIKE '%${SAFE_ACTION}%'"
fi
if [ -n "$ORG_FILTER" ]; then
    SAFE_ORG="$(printf '%s' "$ORG_FILTER" | tr -dc 'A-Za-z0-9-_')"
    [ -n "$SAFE_ORG" ] || comp_fail "--org contains unusable characters"
    HEX_ONLY="$(printf '%s' "$SAFE_ORG" | tr -d '0-9a-fA-F')"
    if [ -z "$HEX_ONLY" ] && [ "${#SAFE_ORG}" -eq 32 ]; then
        WHERE="$WHERE AND org_id = '${SAFE_ORG}'::uuid"
    else
        WHERE="$WHERE AND org_id = (SELECT id FROM organizations WHERE slug = '${SAFE_ORG}')"
    fi
fi

# Aliases are mandatory: an unnested COALESCE() surfaces in json_agg under the
# key "coalesce", which would make the machine-readable export unreadable.
SEL_COLS="id, created_at, COALESCE(org_id::text, '(null)') AS org_id, COALESCE(user_id, '(anonymous)') AS actor, action, resource_type, COALESCE(resource_id, '-') AS resource_id, COALESCE(ip_address, '-') AS ip_address"
HDR="id|created_at|org_id|actor|action|resource_type|resource_id|ip_address"
if [ "$WANT_DETAILS" -eq 1 ]; then
    SEL_COLS="$SEL_COLS, COALESCE(details::text, '{}') AS details"
    HDR="$HDR|details"
fi
BASE_SELECT="SELECT ${SEL_COLS} FROM audit_logs ${WHERE} ORDER BY created_at DESC LIMIT ${LIMIT};"

# Resolve the leg first: the parameter table below must state what WAS observed,
# not what the script intends to observe.
DB_OK=0
SCHEMA_HEAD="(unreachable)"
if comp_db_ready; then
    DB_OK=1
    SCHEMA_HEAD="$(comp_schema_head)"
else
    comp_mark_db_unavailable
fi

comp_report_header \
    "SOC2 audit-trail export" \
    "Criteria addressed: CC6.1 logging of authorised actions, CC7.2 monitoring, PI1.3 completion tracking. Window ${SINCE:-beginning} .. ${UNTIL:-now}."

comp_section "1. Export parameters"
printf '| Parameter | Value |\n|---|---|\n' >>"$COMP_TMP"
comp_kv_row "Window (lower inclusive / upper exclusive)" "${SINCE:-(none)} .. ${UNTIL:-(now)}"
comp_kv_row "Organisation filter" "${ORG_FILTER:-(none)}"
comp_kv_row "Action filter" "${ACTION_FILTER:-(none)}"
comp_kv_row "Row cap" "$LIMIT"
comp_kv_row "Details column" "$([ "$WANT_DETAILS" -eq 1 ] && echo 'included' || echo 'omitted')"
comp_kv_row "Rendering" "$FORMAT"
comp_kv_row "Schema head (alembic)" "$SCHEMA_HEAD"
printf '\n' >>"$COMP_TMP"

if [ "$DB_OK" -eq 0 ]; then
    comp_section "2. EXPORT PRECONDITION NOT MET"
    cat >>"$COMP_TMP" <<'PRE'
**STATUS=UNAVAILABLE.** No database answered, so NO audit rows are evidenced.
Bring the dev stack up (`make dev-up`) or repoint the collector, then re-run.
CC6.1/CC7.2 sampling stays GAP-marked in
[`docs/SOC2-CONTROLS.md`](../../docs/SOC2-CONTROLS.md) until a real export for
the window exists.
PRE
    printf '\n\n**STATUS=UNAVAILABLE** - database leg unreachable\n' >>"$COMP_TMP"
    if [ "$COMP_OUT_STDOUT" -eq 1 ]; then cat "$COMP_RUN_DIR/${COMP_SLUG}.md"; fi
    comp_end "md" "UNAVAILABLE" "database leg unreachable - no audit rows evidenced"
fi

HAS_ORG_COLUMN="$(comp_sql_one "SELECT COUNT(*) FROM information_schema.columns WHERE table_name = 'audit_logs' AND column_name = 'org_id';" || printf '0')"
if [ "$HAS_ORG_COLUMN" != "1" ]; then
    comp_section "2. SCHEMA PRECONDITION NOT MET"
    printf '`audit_logs.org_id` is absent, so this instance predates\n' >>"$COMP_TMP"
    printf '`044_audit_logs_org_id.py` (F8.8). Org-scoped export is impossible\n' >>"$COMP_TMP"
    printf 'here - advance the alembic chain and re-run.\n\n' >>"$COMP_TMP"
    comp_gap "audit_logs.org_id missing - instance predates F8.8"
    printf '**STATUS=UNEVIDENCED** - schema predates F8.8\n' >>"$COMP_TMP"
    if [ "$COMP_OUT_STDOUT" -eq 1 ]; then cat "$COMP_RUN_DIR/${COMP_SLUG}.md"; fi
    comp_end "md" "UNEVIDENCED" "audit_logs.org_id missing (predates F8.8)"
fi

ROWS_IN_RANGE="$(comp_sql_one "SELECT COUNT(*) FROM audit_logs ${WHERE};" || printf '?')"
NULL_ORG_ROWS="$(comp_sql_one "SELECT COUNT(*) FROM audit_logs ${WHERE} AND org_id IS NULL;" || printf '?')"
DISTINCT_ACTORS="$(comp_sql_one "SELECT COUNT(DISTINCT user_id) FROM audit_logs ${WHERE};" || printf '?')"
OLDEST="$(comp_sql_one "SELECT COALESCE(MIN(created_at)::text, '-') FROM audit_logs ${WHERE};" || printf '-')"
NEWEST="$(comp_sql_one "SELECT COALESCE(MAX(created_at)::text, '-') FROM audit_logs ${WHERE};" || printf '-')"

comp_section "2. Range statistics"
printf '| Statistic | Value |\n|---|---|\n' >>"$COMP_TMP"
comp_kv_row "Rows in window" "$ROWS_IN_RANGE"
comp_kv_row "Distinct actors" "$DISTINCT_ACTORS"
comp_kv_row "Oldest event" "$OLDEST"
comp_kv_row "Newest event" "$NEWEST"
comp_kv_row "Legacy rows with NULL org_id" "$NULL_ORG_ROWS"
printf '\n' >>"$COMP_TMP"
cat >>"$COMP_TMP" <<'NOTE'
NULL-`org_id` rows are pre-F8.8 history. By the documented rule they are visible
to platform operators only, so an org-scoped reader never sees them; counting
them here keeps that exclusion VISIBLE rather than silent.
NOTE
printf '\n\n' >>"$COMP_TMP"

comp_section "3. Action histogram (top 20)"
hist_rows="$(comp_sql_rows "SELECT action, COUNT(*) FROM audit_logs ${WHERE} GROUP BY action ORDER BY 2 DESC, 1 LIMIT 20;" || true)"
if [ -n "$hist_rows" ]; then
    printf '%s\n' "$hist_rows" | comp_render_pipe_table "action|events" >>"$COMP_TMP"
    printf '\n' >>"$COMP_TMP"
else
    printf '_No events in this window._\n\n' >>"$COMP_TMP"
fi

comp_section "4. Exported rows"
rows="$(comp_sql_raw "$BASE_SELECT" -A -t -F '|' 2>/dev/null || true)"

render_preview() {
    if [ -n "$rows" ]; then
        printf '%s\n' "$rows" | comp_render_pipe_table "$HDR" >>"$COMP_TMP"
    else
        printf '_No rows in this window._\n\n' >>"$COMP_TMP"
    fi
    printf '\n' >>"$COMP_TMP"
}

case "$FORMAT" in
    csv)
        comp_sql_csv "$BASE_SELECT" >"$COMP_RUN_DIR/${COMP_SLUG}.csv" 2>/dev/null \
            || : >"$COMP_RUN_DIR/${COMP_SLUG}.csv"
        printf 'Full CSV export: `%s` (this directory). Preview of the SAME rows:\n\n' "${COMP_SLUG}.csv" >>"$COMP_TMP"
        render_preview
        ;;
    json)
        # Strip the trailing ';' - a sub-select may not carry one.
        comp_sql_raw "SELECT COALESCE(json_agg(x)::text, '[]') FROM (${BASE_SELECT%;}) x;" -A -t \
            >"$BODY_TMP" 2>/dev/null || : >"$BODY_TMP"
        if [ -s "$BODY_TMP" ]; then
            cp "$BODY_TMP" "$COMP_RUN_DIR/${COMP_SLUG}.json"
            printf 'Machine-readable copy: `%s.json` (this directory).\n\n' "${COMP_SLUG}" >>"$COMP_TMP"
            printf '```json\n' >>"$COMP_TMP"
            cat "$BODY_TMP" >>"$COMP_TMP"
            printf '\n```\n\n' >>"$COMP_TMP"
        else
            printf '_No rows in this window._\n\n' >>"$COMP_TMP"
        fi
        ;;
    *)
        render_preview
        ;;
esac

comp_section "5. Caveats an auditor should read"
cat >>"$COMP_TMP" <<'CAVEAT'
* This export is a **snapshot**, not a tamper-proof log. `routers/audit_logs.py`
  still mounts `DELETE /api/audit-logs/{project_id}/{log_id}` and no
  retention/WORM policy exists - tracked as **GAP-AUD-1** / **GAP-AUD-2** in
  [`docs/SOC2-CONTROLS.md`](../../docs/SOC2-CONTROLS.md).
* Every write can be suppressed globally by `AUDIT_WRITE_DISABLED`
  (`services/audit.py`). Its value is not observable from the database - record
  it out-of-band when filing this evidence.
* Adoption of the shared choke point was opportunistic (F8.8), so legacy inline
  writers may still omit `org_id`.
CAVEAT
printf '\n\n' >>"$COMP_TMP"

STATUS="OK"
SUMMARY="${ROWS_IN_RANGE} row(s) exported as ${FORMAT}"
if [ "$ROWS_IN_RANGE" = "?" ] || [ "$ROWS_IN_RANGE" = "0" ]; then
    STATUS="EMPTY"
    SUMMARY="window holds no audit rows - widen --since/--until or check the instance"
    comp_gap "audit window empty"
fi
printf '**STATUS=%s** - %s\n' "$STATUS" "$SUMMARY" >>"$COMP_TMP"

if [ "$COMP_OUT_STDOUT" -eq 1 ]; then cat "$COMP_RUN_DIR/${COMP_SLUG}.md"; fi

comp_end "md" "$STATUS" "$SUMMARY"
