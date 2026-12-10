{{/*
Naming ------------------------------------------------------------------- */}}
{{- define "iacgenie.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "iacgenie.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "iacgenie.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Value key -> Kubernetes component slug (celeryWorker -> celery-worker). Spelled
out as a table because this helm/sprig build does not expand regex capture
groups, and the slug ends up in object NAMES (RFC 1123) as well as labels.
Usage: include "iacgenie.slug" "celeryWorker"
*/}}
{{- define "iacgenie.slug" -}}
{{- $slugs := dict
      "backend" "backend"
      "celeryWorker" "celery-worker"
      "celeryBeat" "celery-beat"
      "frontend" "frontend"
      "postgresql" "postgresql"
      "redis" "redis"
      "minio" "minio"
      "openbao" "openbao"
      "keycloak" "keycloak" -}}
{{- get $slugs . | default (. | lower | toString) -}}
{{- end -}}

{{/*
Labels. `resourceLabels` for release-shared objects (ConfigMap,
Secret, PVC, Ingress); `labels` adds the component dimension for workloads.
Context: dict "root" <root ctx> ["component" <camelCase name>]
*/}}
{{- define "iacgenie.resourceLabels" -}}
helm.sh/chart: {{ include "iacgenie.chart" . }}
app.kubernetes.io/name: {{ include "iacgenie.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: iacgenie
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
{{- end -}}

{{- define "iacgenie.labels" -}}
{{ include "iacgenie.resourceLabels" .root }}
app.kubernetes.io/component: {{ include "iacgenie.slug" .component }}
{{- end -}}

{{- define "iacgenie.selectorLabels" -}}
app.kubernetes.io/name: {{ include "iacgenie.name" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ include "iacgenie.slug" .component }}
{{- end -}}

{{/*
Images ------------------------------------------------------------------- */}}
{{/*
Resolve one image reference: <registry>/<path>:<tag>, honouring
global.imageRegistry (whole-stack re-point) and global.imageTag (blanket tag).
Usage: include "iacgenie.image" (dict "root" $ "component" "backend")
*/}}
{{- define "iacgenie.image" -}}
{{- $root := .root -}}
{{- $img := get $root.Values.images .component | default dict -}}
{{- $repo := $img.repository | default (printf "iacgenie-%s" .component) -}}
{{- $tag := $img.tag | default "latest" -}}
{{- if $root.Values.global.imageTag -}}{{- $tag = $root.Values.global.imageTag -}}{{- end -}}
{{- $parts := splitList "/" $repo -}}
{{- $head := index $parts 0 -}}
{{- $hasRegistry := and (gt (len $parts) 1) (or (contains "." $head) (contains ":" $head) (eq $head "localhost")) -}}
{{- $registry := "" -}}
{{- if $hasRegistry -}}{{- $registry = $head -}}{{- end -}}
{{- if $root.Values.global.imageRegistry -}}{{- $registry = trimSuffix "/" $root.Values.global.imageRegistry -}}{{- end -}}
{{- $path := $repo -}}
{{- if $hasRegistry -}}{{- $path = join "/" (slice $parts 1) -}}{{- end -}}
{{- if $registry -}}
{{- printf "%s/%s:%s" $registry $path $tag -}}
{{- else -}}
{{- printf "%s:%s" $path $tag -}}
{{- end -}}
{{- end -}}

{{- define "iacgenie.imagePullPolicy" -}}
{{- $root := .root -}}
{{- $img := get $root.Values.images .component | default dict -}}
{{- $img.pullPolicy | default $root.Values.global.imagePullPolicy | default "IfNotPresent" -}}
{{- end -}}

{{/*
Dependency addressing ---------------------------------------------------- */}}
{{/* Bundled workload when enabled, otherwise the operator-supplied endpoint.
    postgres/redis/minio are REQUIRED once disabled (the app cannot run without
    them); openbao/keycloak degrade gracefully — their env keys are omitted. */}}
{{- define "iacgenie.postgresHost" -}}
{{- if .Values.postgresql.enabled -}}
{{- printf "%s-postgresql" (include "iacgenie.fullname" .) -}}
{{- else -}}
{{- required "postgresql.host is required when postgresql.enabled=false" .Values.postgresql.host -}}
{{- end -}}
{{- end -}}

{{- define "iacgenie.redisHost" -}}
{{- if .Values.redis.enabled -}}
{{- printf "%s-redis" (include "iacgenie.fullname" .) -}}
{{- else -}}
{{- required "redis.host is required when redis.enabled=false" .Values.redis.host -}}
{{- end -}}
{{- end -}}

{{- define "iacgenie.minioEndpoint" -}}
{{- if .Values.minio.enabled -}}
{{- printf "%s-minio:%d" (include "iacgenie.fullname" .) (.Values.minio.port | int) -}}
{{- else -}}
{{- $host := required "minio.host is required when minio.enabled=false" .Values.minio.host -}}
{{- if contains ":" $host -}}{{- $host -}}{{- else -}}
{{- printf "%s:%d" $host (.Values.minio.port | int) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "iacgenie.openbaoAddr" -}}
{{- if .Values.openbao.enabled -}}
{{- printf "http://%s-openbao:%d" (include "iacgenie.fullname" .) (.Values.openbao.port | int) -}}
{{- else -}}
{{- .Values.openbao.addr | default "" -}}
{{- end -}}
{{- end -}}

{{- define "iacgenie.keycloakUrl" -}}
{{- if .Values.keycloak.enabled -}}
{{- printf "http://%s-keycloak:%d" (include "iacgenie.fullname" .) (.Values.keycloak.port | int) -}}
{{- else -}}
{{- .Values.keycloak.url | default "" -}}
{{- end -}}
{{- end -}}

{{/*
Fail fast on configurations that can only produce a sick stack.
*/}}
{{- define "iacgenie.requirements" -}}
{{- if and (not .Values.openbao.enabled) (eq (toString (.Values.config.STATE_ENCRYPTION_ENABLED | default "false")) "true") -}}
{{- fail "openbao.enabled=false requires STATE_ENCRYPTION_ENABLED=false (or openbao.addr pointing at your KMS)" -}}
{{- end -}}
{{- if and .Values.celeryBeat.enabled (ne ((.Values.celeryBeat.replicaCount) | int) 1) -}}
{{- fail "celeryBeat.replicaCount must be exactly 1 — two beats double-publish every scheduled tick" -}}
{{- end -}}
{{- end -}}

{{/*
Application env ---------------------------------------------------------- */}}
{{/* Connectivity derived from the dependency switches (compose parity).
    Everything else lives in .Values.config, verbatim. */}}
{{- define "iacgenie.connectivityEnv" -}}
DATABASE_PROVIDER: postgres
POSTGRES_HOST: {{ include "iacgenie.postgresHost" . | quote }}
POSTGRES_PORT: {{ .Values.postgresql.port | int | quote }}
POSTGRES_DATABASE: {{ .Values.postgresql.database | quote }}
POSTGRES_USER: {{ .Values.postgresql.username | quote }}
POSTGRES_SSL_MODE: {{ .Values.postgresql.sslMode | quote }}
REDIS_HOST: {{ include "iacgenie.redisHost" . | quote }}
REDIS_PORT: {{ .Values.redis.port | int | quote }}
REDIS_DB: {{ .Values.redis.db | int | quote }}
MINIO_ENDPOINT: {{ include "iacgenie.minioEndpoint" . | quote }}
{{- $bao := include "iacgenie.openbaoAddr" . -}}
{{- if $bao }}
OPENBAO_ADDR: {{ $bao | quote }}
STATE_ENCRYPTION_OPENBAO_ADDR: {{ $bao | quote }}
{{- end }}
{{- $kc := include "iacgenie.keycloakUrl" . -}}
{{- if $kc }}
KEYCLOAK_URL: {{ $kc | quote }}
{{- end }}
{{- if .Values.keycloak.realm }}
KEYCLOAK_REALM: {{ .Values.keycloak.realm | quote }}
{{- end }}
{{- if .Values.keycloak.clientId }}
KEYCLOAK_CLIENT_ID: {{ .Values.keycloak.clientId | quote }}
{{- end }}
{{- end -}}

{{/* Credentials-bearing env. Kept apart from the ConfigMap on purpose. */}}
{{- define "iacgenie.derivedSecrets" -}}
{{- $pg := .Values.postgresql -}}
{{- $pgPass := $pg.password | default "" | toString -}}
POSTGRES_PASSWORD: {{ $pgPass | quote }}
DATABASE_URL: {{ printf "postgresql+asyncpg://%s%s@%s:%d/%s" $pg.username (ternary (printf ":%s" $pgPass) "" (ne $pgPass "")) (include "iacgenie.postgresHost" .) ($pg.port | int) $pg.database | quote }}
{{- $rp := .Values.redis.password | default "" | toString -}}
{{- if $rp }}
REDIS_PASSWORD: {{ $rp | quote }}
{{- end }}
REDIS_URL: {{ printf "redis://%s%s:%d/%d" (ternary (printf ":%s@" $rp) "" (ne $rp "")) (include "iacgenie.redisHost" .) (.Values.redis.port | int) (.Values.redis.db | int) | quote }}
{{- if .Values.minio.rootUser }}
MINIO_ACCESS_KEY: {{ .Values.minio.rootUser | quote }}
{{- end }}
{{- if .Values.minio.rootPassword }}
MINIO_SECRET_KEY: {{ .Values.minio.rootPassword | quote }}
{{- end }}
{{- if .Values.keycloak.enabled }}
{{- if .Values.keycloak.adminPassword }}
KC_BOOTSTRAP_ADMIN_PASSWORD: {{ .Values.keycloak.adminPassword | quote }}
{{- end }}
{{- if .Values.keycloak.databasePassword }}
KC_DB_PASSWORD: {{ .Values.keycloak.databasePassword | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
Shared storage (compose named volumes: workspaces / plugin cache / licences) -- */}}
{{- define "iacgenie.volumeList" -}}
workspaces:
  claimKey: workspaces
  mountPath: /workspace/sandboxes
plugin-cache:
  claimKey: plugin-cache
  mountPath: /tf-plugin-cache
licenses:
  claimKey: licenses
  mountPath: /app/data/licenses
{{- end -}}

{{- define "iacgenie.claim" -}}
{{- $claims := .root.Values.persistence.existingClaims | default dict -}}
{{- $given := get $claims .key -}}
{{- if $given -}}
{{- $given -}}
{{- else -}}
{{- printf "%s-%s" (include "iacgenie.fullname" .root) .key -}}
{{- end -}}
{{- end -}}

{{- define "iacgenie.dataVolumes" -}}
volumes:
{{- range $name, $v := fromYaml (include "iacgenie.volumeList" .) }}
  - name: {{ $name }}
    {{- if $.Values.persistence.enabled }}
    persistentVolumeClaim:
      claimName: {{ include "iacgenie.claim" (dict "root" $ "key" $v.claimKey) }}
    {{- else }}
    emptyDir: {}
    {{- end }}
{{- end }}
  - name: tmp
    emptyDir: {}
{{- end -}}

{{- define "iacgenie.dataVolumeMounts" -}}
volumeMounts:
{{- range $name, $v := fromYaml (include "iacgenie.volumeList" .) }}
  - name: {{ $name }}
    mountPath: {{ $v.mountPath }}
{{- end }}
  - name: tmp
    mountPath: /tmp
{{- end -}}

{{/* Name of the Secret the workloads consume (chart-owned or operator-supplied). */}}
{{- define "iacgenie.secretRefName" -}}
{{- .Values.secrets.existingSecret | default (printf "%s-secret" (include "iacgenie.fullname" .)) -}}
{{- end -}}

{{/* configMapRef + secretRef pair shared by every backend-image workload. */}}
{{- define "iacgenie.envFrom" -}}
envFrom:
  - configMapRef:
      name: {{ include "iacgenie.fullname" . }}-config
  - secretRef:
      name: {{ include "iacgenie.secretRefName" . }}
{{- end -}}

{{/* secretKeyRef into whichever Secret backs this release. */}}
{{- define "iacgenie.secretKeyRef" -}}
secretKeyRef:
  name: {{ include "iacgenie.secretRefName" .root }}
  key: {{ .key }}
{{- end -}}
