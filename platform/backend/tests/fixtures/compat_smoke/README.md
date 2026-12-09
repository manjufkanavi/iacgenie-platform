# VFY-4.2 nightly compat smoke fixture

Self-contained OpenTofu configuration targeting Floci (local AWS emulator,
`http://127.0.0.1:4566`). Exercises the full stage chain the platform relies
on for simulated applies: `fmt -> init -> validate -> plan -> apply -> destroy`.

Driven nightly by [`.github/workflows/nightly-tofu-compat.yml`](../../../../../.github/workflows/nightly-tofu-compat.yml)
with the SAME pins as the dev stack: OpenTofu v1.12.5 (platform/backend/Dockerfile)
and `floci/floci:2.6.0` (infra/docker-compose/docker-compose.base.yml).

Manual reproduction:

```bash
docker run -d --name floci -p 127.0.0.1:4566:4566 floci/floci:2.6.0
cd platform/backend/tests/fixtures/compat_smoke
tofu fmt -recursive
tofu init -input=false
tofu validate
tofu plan -input=false -out=tfplan
tofu apply -input=false -auto-approve tfplan
tofu destroy -input=false -auto-approve
docker rm -f floci
```
