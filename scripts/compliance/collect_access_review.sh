#!/usr/bin/env bash
# =============================================================================
# scripts/compliance/collect_access_review.sh - SOC2 access-review evidence
# (card P5.7; depends on F8.1/F8.5 tenancy, F8.7 group->role mapping)
#
# Produces the periodic ACCESS REVIEW artefact: who holds which role, where,
# and which grants deserve a second look. The tables queried ARE the tables the
# authorising code reads (repositories/org_repository.py,
# middleware/multi_tenant.py), so the report cannot drift from reality:
#
#   org_memberships        org-scoped authorisation ............ migration 041
#   invitations            expiring single-use invites .......... migration 041
#   project_role_overrides per-workspace elevations ............. migration 041
#   users / team_members   legacy population + pre-F8 ACL ....... migration 0001
#
# Usage:
#   scripts/compliance/collect_access_review.sh
#   scripts/compliance/collect_access_review.sh --org demo-co --out /tmp/ev
#   scripts/compliance/collect_access_review.sh --strict    # exit 1 on any GAP
#
# Options:
#   --org SLUG       restrict the org-scoped queries to one organisation
#   --top N          cap the privileged listing (default 200)
#   --out DIR        evidence root (default <repo>/evidence)
#   --stdout         also print the report to stdout
#   --quiet          suppress progress chatter
#   --strict         exit 1 when a GAP or an unavailable leg is recorded
#
# OFFLINE: talks to the local dev database only (native psql, else the compose
# container). When the database is unreachable, or predates the tenancy
# migrations, the report SAYS SO and marks the control UNEVIDENCED - an empty
# report would masquerade as "nobody is privileged", the opposite of truth.
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./common.sh
. "$HERE/common.sh"

ORG_FILTER=""
TOP_N=200
TENANCY_TABLES="organizations org_memberships invitations project_role_overrides users team_members"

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
        --org)     ORG_FILTER="${2:?--org requires a value}"; shift 2 ;;
        --top)     TOP_N="${2:?--top requires a value}";      shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *)
            if comp_common_flag "$@"; then shift "$COMP_SHIFT"; else
                comp_fail "unknown option: $1 (see --help)"
            fi
            ;;
    esac
done

case "$TOP_N" in ''|*[!0-9]*) comp_fail "--top must be a positive integer" ;; esac

comp_start "collect-access-review"
CSV_SIDECAR="$COMP_RUN_DIR/collect-access-review.privileged.csv"
ERR_TMP="$(mktemp "${TMPDIR:-/tmp}/soc2-accreview-err-XXXXXX")"
trap 'rm -f "$ERR_TMP"' EXIT
: >"$CSV_SIDECAR"

# Org restriction built from a whitelisted literal: slugs are [A-Za-z0-9-_] by
# construction, so anything else is REJECTED rather than escaped-and-hoped-for.
ORG_CLAUSE=""
if [ -n "$ORG_FILTER" ]; then
    SAFE_ORG="$(printf '%s' "$ORG_FILTER" | tr -dc 'A-Za-z0-9-_')"
    [ "$SAFE_ORG" = "$ORG_FILTER" ] || comp_fail "--org must be a plain slug ([A-Za-z0-9-_])"
    ORG_CLAUSE=" AND o.slug = '${SAFE_ORG}'"
fi

# Says WHY a leg failed, so a reader can tell "no data" from "no chance to look".
classify_error() {
    local err="$1"
    case "$err" in
        *"does not exist"*|*"undefined_table"*)
            printf 'TABLE ABSENT - schema predates the migration that creates it' ;;
        *"could not connect"*|*"Connection refused"*|*"server closed"*|*"No such file"*)
            printf 'LEG UNAVAILABLE - nothing listening / container down' ;;
        "")  printf 'EMPTY RESULT SET' ;;
        *)   printf 'QUERY ERROR - %s' "$(printf '%s' "$err" | head -n 1)" ;;
    esac
}

# emit_table <header-cols> <sql> -> markdown table; never aborts the report.
emit_table() {
    local header="$1" sql="$2" rows rc=0 why
    : >"$ERR_TMP"
    rows="$(comp_sql_raw "$sql" -A -t -F '|' 2>"$ERR_TMP")" || rc=$?
    if [ "$rc" -ne 0 ]; then
        why="$(classify_error "$(cat "$ERR_TMP")")"
        comp_warn "'${header%%|*}': $why"
        printf '_Query failed - %s. UNPROVEN, not "zero rows"._\n\n' "$why" >>"$COMP_TMP"
        return 1
    fi
    if [ -z "$rows" ]; then
        printf '_Zero rows._\n\n' >>"$COMP_TMP"
        return 0
    fi
    printf '%s\n' "$rows" | comp_render_pipe_table "$header" >>"$COMP_TMP"
    printf '\n' >>"$COMP_TMP"
    return 0
}

# ---------------------------------------------------------- probe first ------
# Conditions are resolved BEFORE the report body is written, so §2 can state
# facts instead of intentions.
DB_OK=0
MISSING_TABLES=""
SCHEMA_HEAD="(unreachable)"
if comp_db_ready; then
    DB_OK=1
    SCHEMA_HEAD="$(comp_schema_head)"
    for tbl in $TENANCY_TABLES; do
        present="$(comp_sql_one "SELECT to_regclass('public.${tbl}') IS NOT NULL;" || printf '')"
        [ "$present" = "t" ] || MISSING_TABLES="$MISSING_TABLES $tbl"
    done
    MISSING_TABLES="${MISSING_TABLES# }"
else
    comp_mark_db_unavailable
fi

comp_report_header \
    "SOC2 access-review evidence" \
    "Criteria addressed: CC6.1 logical access, CC6.2 registration/authorisation, CC6.3 least privilege and timely removal of access."

comp_section "1. Method"
cat >>"$COMP_TMP" <<'METHOD'
Figures are queried straight from the application database rather than
transcribed, so the artefact and the running system agree by construction.
Collection is idempotent: each run lands in its own dated folder under
`evidence/` and appends one line to `evidence/INDEX.tsv`.

A census is DATA, not a decision. The control completes only when a named
reviewer dispositions §5a and signs §6.
METHOD
printf '\n\n' >>"$COMP_TMP"

comp_section "2. Collection conditions"
printf '| Field | Value |\n|---|---|\n' >>"$COMP_TMP"
comp_kv_row "Collected scope" "${ORG_FILTER:-all organisations}"
comp_kv_row "Privileged listing cap" "$TOP_N"
comp_kv_row "Connection path" "${COMP_DB_PATH:-unresolved}"
comp_kv_row "Database" "$POSTGRES_HOST:$POSTGRES_PORT/$POSTGRES_DB"
comp_kv_row "Schema head (alembic)" "$SCHEMA_HEAD"
if [ "$DB_OK" -eq 1 ]; then
    if [ -n "$MISSING_TABLES" ]; then
        comp_kv_row "Authorisation tables" "MISSING:${MISSING_TABLES// /,}"
    else
        comp_kv_row "Authorisation tables" "present"
    fi
else
    comp_kv_row "Leg" "**UNAVAILABLE**"
fi
printf '\n' >>"$COMP_TMP"

if [ "$DB_OK" -eq 0 ]; then
    comp_section "2b. LEGACY-NULL / TENANCY PRECONDITION"
    cat >>"$COMP_TMP" <<'PRE'
**STATUS=UNAVAILABLE.** No database answered, so NOTHING in this report is
evidenced. Bring the dev stack up (`make dev-up`), or point the collector at a
reachable instance (`POSTGRES_HOST=... ./scripts/compliance/collect_access_review.sh`).
Until a leg exists, CC6.1/CC6.2/CC6.3 stay GAP-marked in
[`docs/SOC2-CONTROLS.md`](../../docs/SOC2-CONTROLS.md).
PRE
    printf '\n\n' >>"$COMP_TMP"
elif [ -n "$MISSING_TABLES" ]; then
    comp_section "2c. SCHEMA PRECONDITION NOT MET"
    MISSING_CSV="$(printf '%s' "$MISSING_TABLES" | tr ' ' ',')"
    printf 'This instance sits at alembic **%s** and is missing `%s`. The org-scoped\n' \
        "$SCHEMA_HEAD" "$MISSING_CSV" >>"$COMP_TMP"
    printf 'authorisation tables arrive with `041_org_tenancy_schema.py` (F8.1). Advance\n' >>"$COMP_TMP"
    printf 'the chain (`cd platform/backend && .venv/bin/python -m alembic upgrade head`)\n' >>"$COMP_TMP"
    printf 'and re-run. Until then CC6.1-CC6.3 are UNEVIDENCED here.\n\n' >>"$COMP_TMP"
    comp_gap "tenancy schema incomplete on $POSTGRES_DB (missing:$MISSING_CSV)"
fi

if [ "$DB_OK" -eq 1 ]; then
    comp_section "3. Population summary"
    printf '| Field | Value |\n|---|---|\n' >>"$COMP_TMP"
    comp_kv_row "Users (all rows)" "$(comp_sql_one "SELECT COUNT(*) FROM users;" || printf '?')"
    comp_kv_row "Users flagged active" "$(comp_sql_one "SELECT COUNT(*) FROM users WHERE is_active IS TRUE;" || printf '?')"
    comp_kv_row "Organisations" "$(comp_sql_one "SELECT COUNT(*) FROM organizations;" 2>/dev/null || printf 'n/a')"
    comp_kv_row "Org memberships" "$(comp_sql_one "SELECT COUNT(*) FROM org_memberships;" 2>/dev/null || printf 'n/a')"
    comp_kv_row "Role overrides" "$(comp_sql_one "SELECT COUNT(*) FROM project_role_overrides;" 2>/dev/null || printf 'n/a')"
    comp_kv_row "Legacy ACL rows (team_members)" "$(comp_sql_one "SELECT COUNT(*) FROM team_members;" || printf '?')"
    printf '\n' >>"$COMP_TMP"

    comp_section "4. Role census (organisation x role)"
    emit_table "org_slug|role|seats" "
        SELECT o.slug, om.role, COUNT(*)
        FROM org_memberships om
        JOIN organizations o ON o.id = om.org_id
        WHERE 1=1${ORG_CLAUSE}
        GROUP BY o.slug, om.role
        ORDER BY o.slug, om.role;" || true

    comp_section "5. Privileged accounts (owner / admin)"
    PRIV_HEADER="org_slug|role|user|user_active|granted_on"
    PRIV_SQL="
        SELECT o.slug, om.role, COALESCE(u.email, om.user_id),
               COALESCE(u.is_active::text, 'null'), om.created_at::date
        FROM org_memberships om
        JOIN organizations o ON o.id = om.org_id
        LEFT JOIN users u ON u.id = om.user_id
        WHERE om.role IN ('owner', 'admin')${ORG_CLAUSE}
        ORDER BY o.slug, om.role, 3
        LIMIT ${TOP_N};"
    priv_rows="$(comp_sql_rows "$PRIV_SQL" || true)"
    if [ -n "$priv_rows" ]; then
        printf '%s\n' "$PRIV_HEADER" >>"$CSV_SIDECAR"
        printf '%s\n' "$priv_rows" >>"$CSV_SIDECAR"
        printf '%s\n' "$priv_rows" | comp_render_pipe_table "$PRIV_HEADER" >>"$COMP_TMP"
        printf '\nSidecar (machine-readable): `collect-access-review.privileged.csv` alongside this report.\n\n' >>"$COMP_TMP"
    else
        emit_table "$PRIV_HEADER" "$PRIV_SQL" || true
    fi

    comp_section "5a. Exceptions requiring a human decision"
    printf '**A. Principals flagged inactive (or unset) who still hold a role**\n\n' >>"$COMP_TMP"
    emit_table "org_slug|role|user_email|granted_on" "
        SELECT o.slug, om.role, u.email, om.created_at::date
        FROM org_memberships om
        JOIN organizations o ON o.id = om.org_id
        JOIN users u ON u.id = om.user_id
        WHERE COALESCE(u.is_active, FALSE) IS NOT TRUE${ORG_CLAUSE}
        ORDER BY o.slug, u.email;" || true

    printf '\n**B. Per-workspace role elevations (outside the org role)**\n\n' >>"$COMP_TMP"
    emit_table "project_id|user_email|role|granted_by|granted_on" "
        SELECT poo.project_id, COALESCE(u.email, poo.user_id), poo.role,
               COALESCE(poo.granted_by, '(unknown)'), poo.created_at::date
        FROM project_role_overrides poo
        LEFT JOIN users u ON u.id = poo.user_id
        ORDER BY poo.created_at DESC
        LIMIT ${TOP_N};" || true

    printf '\n**C. Pre-F8 project ACL rows whose user holds no org membership**\n\n' >>"$COMP_TMP"
    emit_table "project_id|user_id|email|acl_role|status" "
        SELECT tm.project_id, tm.user_id, tm.email, tm.role, COALESCE(tm.status, '(unset)')
        FROM team_members tm
        WHERE NOT EXISTS (SELECT 1 FROM org_memberships om WHERE om.user_id = tm.user_id)
        ORDER BY tm.project_id, tm.email
        LIMIT ${TOP_N};" || true

    comp_section "5b. Invitation hygiene"
    printf '**Distribution of invitation states**\n\n' >>"$COMP_TMP"
    emit_table "state|invitations" "
        SELECT CASE
                 WHEN accepted_at IS NOT NULL THEN 'accepted'
                 WHEN revoked_at  IS NOT NULL THEN 'revoked'
                 WHEN expires_at  <  NOW()    THEN 'expired_not_revoked'
                 ELSE 'pending'
               END,
               COUNT(*)
        FROM invitations
        GROUP BY 1 ORDER BY 1;" || true

    printf '\n**Outstanding invitations older than 14 days**\n\n' >>"$COMP_TMP"
    emit_table "org_slug|email|role|expires_on" "
        SELECT o.slug, i.email, i.role, i.expires_at::date
        FROM invitations i
        JOIN organizations o ON o.id = i.org_id
        WHERE i.accepted_at IS NULL AND i.revoked_at IS NULL
          AND i.expires_at > NOW() AND i.created_at < NOW() - INTERVAL '14 days'
        ORDER BY i.created_at
        LIMIT 50;" || true
fi

comp_section "6. Reviewer sign-off (manual - nothing automates this today)"
cat >>"$COMP_TMP" <<'SIGNOFF'
| Item | Disposition |
|---|---|
| Reviewed by | ______________________ |
| Review date | ____-__-__ |
| Every privileged seat justified | yes / no |
| Departed or inactive principals removed | yes / no |
| Workspace overrides re-granted or withdrawn | yes / no |
| Stale invitations revoked | yes / no |

Nothing in the repository PERSISTS a completed review, so the next reviewer
cannot prove the previous one happened. Tracked as **GAP-ACC-1** in
[`docs/SOC2-CONTROLS.md`](../../docs/SOC2-CONTROLS.md).
SIGNOFF
printf '\n\n' >>"$COMP_TMP"

comp_section "7. Verdict"
if [ "$DB_OK" -eq 0 ]; then
    STATUS="UNAVAILABLE"
    SUMMARY="database leg unreachable - no access claim is evidenced"
elif [ -n "$MISSING_TABLES" ]; then
    STATUS="UNEVIDENCED"
    SUMMARY="instance predates the tenancy schema - census impossible here"
else
    STATUS="PARTIAL"
    SUMMARY="census collected; reviewer sign-off still manual (GAP-ACC-1)"
fi
printf '**STATUS=%s** - %s\n' "$STATUS" "$SUMMARY" >>"$COMP_TMP"

[ -s "$CSV_SIDECAR" ] || rm -f "$CSV_SIDECAR"

if [ "$COMP_OUT_STDOUT" -eq 1 ]; then
    cat "$COMP_RUN_DIR/${COMP_SLUG}.md"
fi

comp_end "md" "$STATUS" "$SUMMARY"
