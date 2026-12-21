{{/*
Rule 1, chart side. Returns contentExternal.workDir, or aborts the render.

Mirrors assert_not_under_scrapped_data() in
content-external/exporter/api/config.py. Rule 1 is asserted in three places
because one is easy to bypass: docker-compose.yml (A5), here (A8), and the
service itself (A10).

This is a helper that RETURNS the value rather than a standalone guard block,
because the deployment cannot use workDir without going through it — a guard
block can be deleted and everything still renders.

Component-wise, not substring: /var/lib/scrapped-data-archive is a different
directory and is allowed; /uploads/scrapped-data/x is not.
*/}}
{{- define "ckb.contentExternal.workDir" -}}
{{- $wd := .Values.contentExternal.workDir | default "" -}}
{{- if not $wd -}}
{{- fail "contentExternal.workDir must be set — it holds the run lock and the deletion journal" -}}
{{- end -}}
{{- if not (hasPrefix "/" $wd) -}}
{{- fail (printf "contentExternal.workDir must be an absolute path, got %q" $wd) -}}
{{- end -}}
{{- $cleaned := clean $wd -}}
{{- if contains ".." $cleaned -}}
{{- fail (printf "contentExternal.workDir must be normalised with no '..' segments, got %q" $wd) -}}
{{- end -}}
{{- range $part := splitList "/" (lower $cleaned) -}}
{{- if eq $part "scrapped-data" -}}
{{- fail (printf "rule 1: contentExternal.workDir (%q) is inside a 'scrapped-data' tree. Everything written there is zipped into the Global Classifier's payload on the next hourly run, silently. Point it at this service's own PVC." $wd) -}}
{{- end -}}
{{- end -}}
{{- $cleaned -}}
{{- end -}}

{{/*
A14, chart side. Returns contentExternal.persistence.accessMode, or aborts.

The third of A14's three deployment facts, and the one that had no mechanism.
`replicas: 1` and `strategy: Recreate` are asserted by being written in the
deployment template, where deleting them is a visible act. The access mode was
only a comment, and a comment does not survive someone switching to an RWX
storage class to make a rollout work.

Why RWX is refused rather than warned about. F2's flock is the entire defence
against an export and a drain overlapping (flagged risk 8), and flock is sound
only within one kernel. On NFS/EFS/CephFS it is advisory and routinely not
honoured across nodes, so two pods both "acquire" it and run concurrent
exports WITH NO ERROR. On RWO the second pod simply cannot mount, which is a
broken deploy rather than corrupted state — so RWO is the safe failure and RWX
is the silent one.

Same shape as ckb.contentExternal.workDir: a helper that RETURNS the value, so
the PVC cannot be rendered without going through the guard. A standalone
guard block can be deleted and everything still renders.
*/}}
{{- define "ckb.contentExternal.accessMode" -}}
{{- $mode := .Values.contentExternal.persistence.accessMode | default "" -}}
{{- if not $mode -}}
{{- fail "contentExternal.persistence.accessMode must be set — it must be ReadWriteOnce, because F2's run lock depends on flock, which is only sound within one kernel" -}}
{{- end -}}
{{- if ne $mode "ReadWriteOnce" -}}
{{- fail (printf "A14: contentExternal.persistence.accessMode must be ReadWriteOnce, got %q. The run lock is an flock and is only sound within one kernel. On a ReadWriteMany volume (NFS/EFS/CephFS) flock is advisory and routinely not honoured across nodes, so an export and a drain would run concurrently with no error at all — a drain deleting a key an export just re-published. Use a block or local-backed StorageClass." $mode) -}}
{{- end -}}
{{- $mode -}}
{{- end -}}

{{/*
L11, chart side. Returns contentExternal.vaultAgent.auth.method, or aborts.

The built-in Vault Agent sidecar (contentExternal.vaultAgent) keeps the token
the llm-module sink reads on every operation fresh, as compose's
vault-agent-content does. Same shape as the two helpers above: the sidecar's
config cannot be rendered without going through this.

What it refuses, and why:
- an unknown method;
- `kubernetes` without a named service account. The Vault role binds to a
  service account; binding it to `default` hands the credential to every pod
  in the namespace that runs as `default`;
- `approle` without the Secret holding role_id and secret_id;
- VAULT_TOKEN_PATH also set in contentExternal.env. The sidecar sets it from
  the same value it mounts the token with; a second value would win or lose
  by list order, and a token path that misses the mount is `credential
  unavailable` on every push. (Vault's address is CKB_VAULT in constants.ini,
  not an env var the chart sets.)
- the Vault Agent Injector's annotation as well. Two agents would each write
  a token, to different places.
*/}}
{{- define "ckb.contentExternal.vaultAgentMethod" -}}
{{- $va := .Values.contentExternal.vaultAgent -}}
{{- $method := $va.auth.method | default "" -}}
{{- if not (has $method (list "kubernetes" "approle")) -}}
{{- fail (printf "contentExternal.vaultAgent.auth.method must be kubernetes or approle, got %q" $method) -}}
{{- end -}}
{{- if and (eq $method "kubernetes") (not (include "ckb.contentExternal.serviceAccountName" .)) -}}
{{- fail "contentExternal.vaultAgent.auth.method=kubernetes needs a named service account: set contentExternal.serviceAccount.create=true or contentExternal.serviceAccount.name. The Vault role binds to it, and binding it to `default` would hand the llm-module credential to every pod in the namespace that runs as `default`." -}}
{{- end -}}
{{- if and (eq $method "approle") (not $va.auth.approleSecret.name) -}}
{{- fail "contentExternal.vaultAgent.auth.method=approle needs contentExternal.vaultAgent.auth.approleSecret.name: a Secret holding the role_id and secret_id. Note that vault/init.sh gives secret_id a 24h TTL, so something must rotate that Secret — kubernetes auth needs no rotation." -}}
{{- end -}}
{{- range concat (.Values.contentExternal.env | default list) (.Values.contentExternal.extraEnv | default list) -}}
{{- if eq .name "VAULT_TOKEN_PATH" -}}
{{- fail (printf "contentExternal.env or extraEnv sets %s, but contentExternal.vaultAgent is enabled and sets it itself (vaultAgent.tokenMountPath). Remove it." .name) -}}
{{- end -}}
{{- end -}}
{{- if hasKey (.Values.contentExternal.podAnnotations | default dict) "vault.hashicorp.com/agent-inject" -}}
{{- fail "contentExternal.vaultAgent is enabled AND podAnnotations asks the Vault Agent Injector for an agent. Use one: two agents write two tokens, and the service reads only one of them." -}}
{{- end -}}
{{- $method -}}
{{- end -}}

{{/*
Stage H, chart side. Returns contentExternal.storeBackend, or aborts.

The object-store backend is a scalar value rather than an env entry so one
values.yaml serves every environment: staging flips it with --set, which on
the env list would replace the whole list. The deployment renders
CONTENT_EXTERNAL_STORE_BACKEND from it, and for azure_blob also
AZURE_STORAGE_CONTAINER and VAULT_SECRET_PATH. Same shape as the helpers
above: the deployment cannot render those without going through this.

What it refuses, and why:
- an unknown backend;
- azure_blob with no container. The service would refuse the first run by
  name; failing the render says so before anything is installed;
- azure_blob with no Vault agent, neither the sidecar nor the injector
  annotation. The credential is read through the agent's token, so every
  run would fail with ConfigurationError;
- a rendered name also set in env or extraEnv. Two values would win or lose
  by list order;
- azure.searchVaultSecretPath (the Azure AI Search indexer trigger) without
  azure_blob. The indexer reads the Azure container, and the service refuses
  to start with it on any other backend. AZURE_SEARCH_VAULT_SECRET_PATH is
  then a rendered name too, and with azure_blob already requiring a Vault
  agent, its key is read through the same token.
*/}}
{{- define "ckb.contentExternal.storeBackend" -}}
{{- $ce := .Values.contentExternal -}}
{{- $backend := $ce.storeBackend | default "s3" -}}
{{- if not (has $backend (list "s3" "azure_blob")) -}}
{{- fail (printf "contentExternal.storeBackend must be s3 or azure_blob, got %q" $backend) -}}
{{- end -}}
{{- $rendered := list "CONTENT_EXTERNAL_STORE_BACKEND" "AZURE_SEARCH_VAULT_SECRET_PATH" -}}
{{- if and ($ce.azure).searchVaultSecretPath (ne $backend "azure_blob") -}}
{{- fail "contentExternal.azure.searchVaultSecretPath (the Azure AI Search indexer trigger) needs contentExternal.storeBackend=azure_blob: the indexer reads the Azure container, and the service refuses to start with it on any other backend." -}}
{{- end -}}
{{- if eq $backend "azure_blob" -}}
{{- $rendered = concat $rendered (list "AZURE_STORAGE_CONTAINER" "VAULT_SECRET_PATH") -}}
{{- if not ($ce.azure).container -}}
{{- fail "contentExternal.storeBackend=azure_blob needs contentExternal.azure.container: the container must already exist, and this service never creates or guesses one." -}}
{{- end -}}
{{- $injector := hasKey ($ce.podAnnotations | default dict) "vault.hashicorp.com/agent-inject" -}}
{{- if not (or $ce.vaultAgent.enabled $injector) -}}
{{- fail "contentExternal.storeBackend=azure_blob reads its credential from Vault through an agent token: set contentExternal.vaultAgent.enabled=true (with serviceAccount.create=true for kubernetes auth), or use the Vault Agent Injector's annotations." -}}
{{- end -}}
{{- end -}}
{{- range concat ($ce.env | default list) ($ce.extraEnv | default list) -}}
{{- if has .name $rendered -}}
{{- fail (printf "contentExternal.env or extraEnv sets %s, which the deployment renders from contentExternal.storeBackend / azure. Remove it and set those values instead." .name) -}}
{{- end -}}
{{- end -}}
{{- $backend -}}
{{- end -}}

{{/*
The service account content-external runs as: the created one, the named one,
or empty (the namespace default, rendered as no serviceAccountName at all).
*/}}
{{- define "ckb.contentExternal.serviceAccountName" -}}
{{- $sa := .Values.contentExternal.serviceAccount | default dict -}}
{{- if $sa.create -}}
{{- $sa.name | default .Values.contentExternal.nameOverride -}}
{{- else -}}
{{- $sa.name | default "" -}}
{{- end -}}
{{- end -}}

{{/*
ruuter-internal's constants.ini: the repo file (charts/ckb/constants.ini, a
link to the root constants.ini) with BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID set
from ruuterInternal.chatbotWidgetDomainId when that value is given.

The constant names the chatbot widget domain whose "LLM module active" toggle
gates the content-external export (TEMPLATES/pipeline/content-export-gate.yml).
It differs per deployment, so it is a value rather than a line committed to
constants.ini. Empty leaves the file as it is: the repo ships the constant
empty, which keeps the export unarmed.

Aborts the render on a value that is not a UUID (it is written into an ini
line, so nothing else may get in), and on a constants.ini without exactly one
BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID line, which is also what a Windows checkout
gives: the link arrives as a text file holding "../../constants.ini".
*/}}
{{/*
content-external's constants.ini: the repo file (charts/ckb/constants.ini, a
link to the root constants.ini), with AZURE_SEARCH_ENDPOINT set from
contentExternal.azure.searchEndpoint when that value is given. The repo ships
that constant empty: the search service's address differs per deployment, so
it is a value, as ruuterInternal.chatbotWidgetDomainId is. Only this pod's
copy changes, so setting it does not restart ruuter-internal.

Aborts the render when the file has no CKB_RUUTER_INTERNAL=http(s)://... line,
because the exporter has no endpoint defaults in code and would crash-loop at
startup with "CKB_RUUTER_INTERNAL is empty". A Windows checkout causes exactly
this: the link arrives as a text file holding "../../constants.ini". Skipped
when contentExternal.env or extraEnv sets CKB_RUUTER_INTERNAL, which overrides
the file.

Also aborts, for the same reason, when the indexer trigger is on
(azure.searchVaultSecretPath) and no https:// AZURE_SEARCH_ENDPOINT results;
on a searchEndpoint that is not one https:// URL without whitespace (it is
written into an ini line); and on a file without exactly one
AZURE_SEARCH_ENDPOINT line to set.
*/}}
{{- define "ckb.contentExternal.constantsIni" -}}
{{- $ini := .Files.Get "constants.ini" -}}
{{- $overridden := false -}}
{{- $searchOverridden := false -}}
{{- range concat (.Values.contentExternal.env | default list) (.Values.contentExternal.extraEnv | default list) -}}
{{- if eq .name "CKB_RUUTER_INTERNAL" -}}
{{- $overridden = true -}}
{{- end -}}
{{- if eq .name "AZURE_SEARCH_ENDPOINT" -}}
{{- $searchOverridden = true -}}
{{- end -}}
{{- end -}}
{{- if and (not $overridden) (not (regexMatch "(?m)^CKB_RUUTER_INTERNAL=https?://\\S+" $ini)) -}}
{{- fail "charts/ckb/constants.ini has no CKB_RUUTER_INTERNAL=http(s)://... line, so content-external would refuse to start. On Windows the link checks out as a text file holding \"../../constants.ini\": render from Linux or CI" -}}
{{- end -}}
{{- $searchLine := "(?m)^AZURE_SEARCH_ENDPOINT=.*$" -}}
{{- $searchEndpoint := (.Values.contentExternal.azure).searchEndpoint | default "" | trim -}}
{{- if $searchEndpoint -}}
{{- if not (regexMatch "^https://\\S+$" $searchEndpoint) -}}
{{- fail (printf "contentExternal.azure.searchEndpoint must be one https:// URL (it is sent the search service's admin key), e.g. https://{service_name}.search.windows.net; got %q" $searchEndpoint) -}}
{{- end -}}
{{- if ne (len (regexFindAll $searchLine $ini -1)) 1 -}}
{{- fail "contentExternal.azure.searchEndpoint is set, but charts/ckb/constants.ini has no single AZURE_SEARCH_ENDPOINT line to set. On Windows the link checks out as a text file: render from Linux or CI" -}}
{{- end -}}
{{- $ini = regexReplaceAllLiteral $searchLine $ini (printf "AZURE_SEARCH_ENDPOINT=%s" $searchEndpoint) -}}
{{- end -}}
{{- if and (.Values.contentExternal.azure).searchVaultSecretPath (not $searchOverridden) (not (regexMatch "(?m)^AZURE_SEARCH_ENDPOINT=https://\\S+" $ini)) -}}
{{- fail "contentExternal.azure.searchVaultSecretPath switches the Azure AI Search indexer trigger on, which needs the search service's address: set contentExternal.azure.searchEndpoint, e.g. https://{service_name}.search.windows.net on the public cloud. content-external would otherwise refuse to start with \"AZURE_SEARCH_ENDPOINT is empty\"" -}}
{{- end -}}
{{- $ini -}}
{{- end -}}

{{- define "ckb.ruuterInternal.constantsIni" -}}
{{- $ini := .Files.Get "constants.ini" -}}
{{- /* constants.ini is copied into ConfigMaps as it is, comments included. So
  every line that mentions CENTOPS_API (a comment, an escaped or split key,
  any separator) must be the empty assignment itself. The line is not
  printed: it may hold the secret. */}}
{{- range regexSplit "\r\n|\r|\n" $ini -1 -}}
{{- if and (contains "CENTOPS_API" .) (not (regexMatch "^CENTOPS_API_(KEY|SECRET)=[ \t]*$" .)) -}}
{{- fail "constants.ini must keep CENTOPS_API_KEY and CENTOPS_API_SECRET empty (exactly \"CENTOPS_API_KEY=\" and \"CENTOPS_API_SECRET=\", no other line mentioning them): it is copied into ConfigMaps. Give them as ruuterInternal.centops instead" -}}
{{- end -}}
{{- end -}}
{{- $domain := .Values.ruuterInternal.chatbotWidgetDomainId | default "" | trim -}}
{{- if $domain -}}
{{- if not (regexMatch "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$" $domain) -}}
{{- fail (printf "ruuterInternal.chatbotWidgetDomainId must be a chatbot widget domain UUID (widget_domains.domain_id), got %q" $domain) -}}
{{- end -}}
{{- $line := "(?m)^BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID=.*$" -}}
{{- if ne (len (regexFindAll $line $ini -1)) 1 -}}
{{- fail "ruuterInternal.chatbotWidgetDomainId is set, but charts/ckb/constants.ini has no single BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID line to set. On Windows the link checks out as a text file: render from Linux or CI" -}}
{{- end -}}
{{- $ini = regexReplaceAll $line $ini (printf "BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID=%s" (lower $domain)) -}}
{{- end -}}
{{- $ini -}}
{{- end -}}

{{/*
Secrets. The chart ships no usable passwords: each Secret is either made by
the chart from a value you must give (--set-string or a values file kept out
of git), or is an existing Secret you name. Rendering fails if neither is
given. The *-secret.yaml templates pass values through toString because
--set reads a digits-only value as a number.
*/}}

{{/*
"?sslmode=<mode>" for a JDBC URL, or nothing when mode is empty (pgjdbc's
default, prefer, which falls back to plain text).
*/}}
{{- define "ckb.jdbcSslParam" -}}
{{- if . -}}
{{- if not (has . (list "disable" "allow" "prefer" "require" "verify-ca" "verify-full")) -}}
{{- fail (printf "sslMode must be one of disable, allow, prefer, require, verify-ca, verify-full; got %q" .) -}}
{{- end -}}
?sslmode={{ . }}
{{- end -}}
{{- end -}}

{{/* CKB database: Secret with the key "password". */}}
{{- define "ckb.database.secretName" -}}
{{- if .Values.database.secret.create -}}
{{ .Release.Name }}-db-secret
{{- else -}}
{{ required "database.secret.existingSecret is required when database.secret.create is false" .Values.database.secret.existingSecret }}
{{- end -}}
{{- end -}}

{{/* TIM database: Secret with the key "POSTGRES_PASSWORD". */}}
{{- define "ckb.timPostgresql.secretName" -}}
{{ required "timPostgresql.secret.name is required" .Values.timPostgresql.secret.name }}
{{- end -}}

{{/* TIM: Secret with the keys "oauth2_client_secret" and "jwt_integration_key_store_password". */}}
{{- define "ckb.tim.secretName" -}}
{{ required "tim.secret.name is required" .Values.tim.secret.name }}
{{- end -}}

{{/*
CentOps: Secret with the keys "api_key" and "api_secret", or empty when the
sync is not configured.
*/}}
{{- define "ckb.centops.secretName" -}}
{{- with .Values.ruuterInternal.centops -}}
{{- if .existingSecret -}}
{{ .existingSecret }}
{{- else if or .apiKey .apiSecret -}}
{{ $.Release.Name }}-centops-secret
{{- end -}}
{{- end -}}
{{- end -}}

{{/* OpenSearch logins: Secret with the keys "admin-password" and "search-service-password". */}}
{{- define "ckb.opensearch.authSecretName" -}}
{{ .Values.opensearch.security.existingSecret | default (printf "%s-opensearch-auth" .Release.Name) }}
{{- end -}}

{{/* OpenSearch certificates: Secret with ca.crt, node.crt, node.key, admin.crt and admin.key. */}}
{{- define "ckb.opensearch.tlsSecretName" -}}
{{ .Values.opensearch.tls.existingSecret | default (printf "%s-opensearch-tls" .Release.Name) }}
{{- end -}}

{{/*
What OpenSearch's certificates must match: the Service name, the namespace
and both DNs, or the existing Secret's name. The chart makes its own
certificates anew, and restarts OpenSearch and search-service, when it changes.
*/}}
{{- define "ckb.opensearch.certInputs" -}}
{{ .Values.opensearch.nameOverride | default "opensearch-node" }}|{{ .Release.Namespace }}|{{ .Values.opensearch.tls.nodeDn }}|{{ .Values.opensearch.tls.adminDn }}|{{ .Values.opensearch.tls.existingSecret }}
{{- end -}}

{{/*
Pod annotation that restarts OpenSearch and search-service when their
certificates change: the inputs above, plus the CA and node certificate the
Secret holds now, so a rotated existing Secret counts too. Rendering without
access to the cluster sees only the inputs.
*/}}
{{- define "ckb.opensearch.certChecksum" -}}
{{- $secret := lookup "v1" "Secret" .Release.Namespace (include "ckb.opensearch.tlsSecretName" .) -}}
{{- $data := dict -}}
{{- if $secret -}}
{{- $data = $secret.data | default dict -}}
{{- end -}}
{{- printf "%s|%s|%s" (include "ckb.opensearch.certInputs" .) (get $data "ca.crt") (get $data "node.crt") | sha256sum -}}
{{- end -}}

{{/* RabbitMQ: Secret with the keys "username" and "password". */}}
{{- define "ckb.rabbitmq.secretName" -}}
{{- if .Values.rabbitmq.auth.create -}}
{{ .Release.Name }}-rabbitmq-secret
{{- else -}}
{{ required "rabbitmq.auth.existingSecret is required when rabbitmq.auth.create is false" .Values.rabbitmq.auth.existingSecret }}
{{- end -}}
{{- end -}}

{{/*
Broker env for a scrapper container: (dict "root" $ "component" "scrapperServer").
Kubernetes fills $(RABBITMQ_USER) and $(RABBITMQ_PASSWORD) in BROKER_URL, so the
password is not in the pod spec. The component's own env may not set these
names: Kubernetes keeps the last duplicate, which would override them.
*/}}
{{- define "ckb.scrapper.brokerEnv" -}}
{{- $component := .component -}}
{{- with .root -}}
{{- range (index .Values $component).env }}
{{- if has .name (list "BROKER_URL" "RABBITMQ_USER" "RABBITMQ_PASSWORD") }}
{{- fail (printf "%s.env must not set %s: the chart builds the broker login from rabbitmq.auth" $component .name) }}
{{- end }}
{{- end -}}
- name: RABBITMQ_USER
  valueFrom:
    secretKeyRef:
      name: {{ include "ckb.rabbitmq.secretName" . }}
      key: username
- name: RABBITMQ_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "ckb.rabbitmq.secretName" . }}
      key: password
- name: BROKER_URL
  value: "pyamqp://$(RABBITMQ_USER):$(RABBITMQ_PASSWORD)@{{ .Values.rabbitmq.nameOverride }}:{{ .Values.rabbitmq.service.amqpPort }}/{{ .Values.rabbitmq.auth.vhost }}"
{{- end -}}
{{- end -}}

{{/*
S3_ENDPOINT_URL for the scrapper: the object storage uploaded files are fetched
from, and the only address it may reach that is not public. Taken from
fileProcessing.env, which signs the URLs, so the two cannot differ. An entry in
scrapperCelery.env is used instead if there is one.
*/}}
{{- define "ckb.scrapper.objectStorageEnv" -}}
{{- $own := false -}}
{{- range .Values.scrapperCelery.env }}{{ if eq .name "S3_ENDPOINT_URL" }}{{ $own = true }}{{ end }}{{ end -}}
{{- if not $own -}}
{{- range .Values.fileProcessing.env }}
{{- if eq .name "S3_ENDPOINT_URL" -}}
- name: S3_ENDPOINT_URL
  value: {{ .value | quote }}
{{- end }}
{{- end }}
{{- end -}}
{{- end -}}

{{/* Match the user and group of the application's runtime image. */}}
{{- define "ckb.containerSecurityContext" -}}
{{- toYaml (merge (dict "runAsUser" .uid "runAsGroup" .uid) .settings) -}}
{{- end -}}
