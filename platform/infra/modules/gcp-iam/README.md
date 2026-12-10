# gcp-iam

GA GCP Terraform module: workload service accounts, project custom roles and
IAM bindings. Part of the P5.2 GCP module set.

## Stance

- **No key files, ever.** Authentication flows through Workload Identity
  Federation (`workload_identity_bindings`); SA key JSON is a rotation liability
  the module refuses to manufacture.
- **Deterministic custom role ids:** `roles/<key>` — sibling stacks grant them
  without circular references.
- **Least privilege by composition:** this module grants nothing implicitly;
  every binding is declared.

## Interface contract

| Input | Type | Required | Notes |
|-------|------|----------|-------|
| `project_id` | string | yes | Validated GCP project ID. |
| `service_accounts` | map(object) | no | Key = account_id (6-30 char GCP rules, validated). Optional `display_name`/`description`. |
| `custom_roles` | map(object) | no | `{ key = { title, description?, permissions[], stage? } }`; role_id = `roles/<key>`; stage ∈ ALPHA/BETA/GA. |
| `project_role_bindings` | map(object) | no | `{ key = { role, members[] } }`; role must be `roles/…`/`iam/…`; members validated against GCP identity forms (serviceAccount:/user:/group:/domain:/principal(Set)://, allUsers, allAuthenticatedUsers). |
| `workload_identity_bindings` | map(object) | no | External OIDC `principal(Set)://` member allowed to impersonate a module SA (reference by key or absolute path); grants `roles/iam.workloadIdentityUser`. |

| Output | Shape | Consumers |
|--------|-------|-----------|
| `service_accounts` | map(key => object(email, unique_id, name, id, member)) | anything needing SA identity |
| `service_account_emails` | map(key => email) | gcp-compute / gcp-gke `service_account_email` |
| `custom_roles` | map(key => object(role_id, name)) | grant plumbing |
| `project_bindings` | map(key => object(role, members)) | echo/audit |
| `workload_identity_bindings` | map(key => object(service_account, member)) | CI trust configuration |

## Usage

See [`examples/minimal`](examples/minimal). Typical wiring: create the SA here,
hand its email to `gcp-compute`/`gcp-gke`, grant data-plane roles via
`project_role_bindings` (or bucket-scoped bindings fed by `gcp-storage.bucket_names`).

## Operational notes

- Binding entries expand deterministically (`"<key>|<member>"`), so plans stay
  stable across runs and destroys reverse creations cleanly.
- Pure declarative HCL: no apply-time hooks, no remote-state reads.
