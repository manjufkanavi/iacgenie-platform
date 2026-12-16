# CI Migration Evidence — GitHub Actions → Gitea Actions (self-hosted runner)

Date: 2026-12-16 (21:33–21:45 IST / 16:04–16:06 UTC run window)
Trigger commit: 4182d79b7c3a09955f3e26065d835b49d86492ab ("docs(ci): G5 migration proof — trigger + evidence scaffold"; carried local-ahead 7124bbf hook-retry hardening)
Run(s):
  - Run #5 (id=5), https://gitea.iacgenie.com/manjufkanavi/iacgenie-platform/actions/runs/5 — status: SUCCESS, duration ~2m14s (job log 16:04:36.37Z → 16:06:50.20Z), head_sha 4182d79b…, event: push
  - Second run triggered by this evidence push: recorded below after completion.
Deployed SHA (both remotes): 4182d79b7c3a09955f3e26065d835b49d86492ab (origin == gitea; VM clone reset --hard origin/main at 4182d79 per run log)

## Pipeline run log excerpts
From actions_log …/05/5.log.zst (run #5):

    TASK [Stage 8 | Assert all platform containers healthy] ***
    ok: [localhost] => { "changed": false, "msg": "All assertions passed" }

    TASK [Stage 9 | Run verify-prod.sh] ****
    ok: [localhost]

    PLAY RECAP *****
    localhost : ok=53  changed=2  unreachable=0  failed=0  skipped=14  rescued=0  ignored=0

    APP_RESPONSE=$(curl -fsS --max-time 20 https://app.iacgenie.com/ ...
    AUTH_CODE=$(curl -s -o /dev/null -w '%{http_code}' https://auth.iacgenie.com/realms/iacgenie/.well-known/openid-configuration ...)
    public endpoints OK

    ::group::Run shred -u /tmp/prod-vars.yml ...   (secret cleanup step ran)

VM clone sync (same log): `git fetch … +4182d79b…:refs/remotes/origin/main` then `git reset --hard origin/main`.

## Post-run container health (VM)
Identical to pre-push baseline — all healthy, no regressions:

    iacgenie_backend        Up (healthy)
    iacgenie_celery_beat    Up (healthy)
    iacgenie_celery_worker  Up (healthy)
    iacgenie_cloudflared    Up (healthy)
    iacgenie_frontend       Up (healthy)
    iacgenie_gitea          Up (healthy)
    iacgenie_keycloak       Up (healthy)
    iacgenie_minio          Up (healthy)
    iacgenie-nginx          Up (healthy)
    iacgenie_openbao        Up (healthy)
    iacgenie_pgbouncer      Up (healthy)
    iacgenie_postgres       Up (healthy)
    iacgenie_redis          Up (healthy)
    iacgenie_tofu_runner    Up (healthy)

## External endpoint checks
- app:   https://app.iacgenie.com/ → HTTP 200
- auth:  https://auth.iacgenie.com/realms/iacgenie/.well-known/openid-configuration → HTTP 200
- gitea: https://gitea.iacgenie.com/ → HTTP 200

## Remote SHA parity
After trigger push (pre-evidence):
    origin: 4182d79b7c3a09955f3e26065d835b49d86492ab  refs/heads/main
    gitea:  4182d79b7c3a09955f3e26065d835b49d86492ab  refs/heads/main

Note on the trigger push: the pre-push hook's mirror leg initially failed due to a
pre-existing refspec-parsing bug in .git/hooks/pre-push (it read only 2 of git's 4
pre-push stdin fields, so it built the refspec "refs/heads/main:<local-sha>"). Fixed
the installed local hook to read all 4 fields, then completed the mirror leg manually
with `git push gitea main` (the hook's own documented recovery path). The fixed hook
was exercised on that manual push and parsed the refspec correctly
("Mirroring [refs/heads/main:refs/heads/main]").

## Second run (evidence push)
This evidence-final push itself triggers a second prod-deploy run (run #6) on the
Gitea runner. At commit time it had not started yet (it is triggered by this push),
so per mission rules it is recorded honestly: **second run in flight at report time;
verify later** via the tasks API / actions/runs page. Its result is reported in the
mission summary after polling.
