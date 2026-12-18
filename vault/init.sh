#!/bin/sh
set -e

VAULT_ADDR="${VAULT_ADDR:-http://vault:8200}"
UNSEAL_FILE="/vault/data/unseal-keys.json"
RECOVERY_FILE="/vault/data/recovery-keys.json"
INIT_TOKEN_FILE="/vault/data/init-token"
INIT_FLAG="/vault/data/.initialized"
CREDS="/agent/credentials"

# The AppRoles vault-init hands credentials to: "<file prefix>:<role name>".
ROLES="gui:gui-service cron:cron-manager-service llm:llm-orchestration-service cleaner:cleaner-service content:content-external-service"

# A Vault with TLS: CKB_VAULT_CACERT in the root .env, passed in as VAULT_CACERT.
CURL_TLS=""
if [ -n "$VAULT_CACERT" ]; then
    CURL_TLS="--cacert $VAULT_CACERT"
fi

echo "=== Vault Init ==="

# ── wait for vault ──────────────────────────────────────────────

echo "Waiting for Vault..."
READY=""
for i in $(seq 1 30); do
    # Any of these codes means Vault is reachable and ready to talk to:
    #   200 = healthy/unsealed
    #   429 = standby
    #   501 = not yet initialized  ← this is the normal state on first boot
    #   503 = sealed
    # -f is intentionally NOT used here so we get the status code on non-2xx responses.
    HTTP_CODE=$(curl -s $CURL_TLS -o /dev/null -w "%{http_code}" "$VAULT_ADDR/v1/sys/health" 2>/dev/null || echo "000")
    case "$HTTP_CODE" in
        200|429|501|503)
            echo "Vault is ready (HTTP $HTTP_CODE)"
            READY=1
            break
            ;;
    esac
    echo "Waiting... ($i/30) (got: $HTTP_CODE)"
    sleep 2
done
if [ -z "$READY" ]; then
    echo "Vault did not answer at $VAULT_ADDR. With https, check that VAULT_CACERT names the CA of its certificate" >&2
    exit 1
fi

# ── helpers ─────────────────────────────────────────────────────

vault_post() {
    curl -sf $CURL_TLS -X POST \
        -H "Content-Type: application/json" \
        -H "X-Vault-Token: $TOKEN" \
        -d "$2" \
        "$VAULT_ADDR$1" || true
}

vault_put_policy() {
    POLICY_JSON=$(printf '%s' "$2" | jq -Rs '{"policy":.}')
    curl -sf $CURL_TLS -X POST \
        -H "Content-Type: application/json" \
        -H "X-Vault-Token: $TOKEN" \
        -d "$POLICY_JSON" \
        "$VAULT_ADDR/v1/sys/policies/acl/$1" >/dev/null
    echo "Policy $1 written"
}

vault_get() {
    curl -sf $CURL_TLS \
        -H "X-Vault-Token: $TOKEN" \
        "$VAULT_ADDR$1"
}

do_unseal() {
    echo "Unsealing..."
    for KEY in \
        "$(jq -r '.keys[0]' "$UNSEAL_FILE")" \
        "$(jq -r '.keys[1]' "$UNSEAL_FILE")" \
        "$(jq -r '.keys[2]' "$UNSEAL_FILE")"; do
        curl -sf $CURL_TLS -X POST \
            -H "Content-Type: application/json" \
            -d "{\"key\":\"$KEY\"}" \
            "$VAULT_ADDR/v1/sys/unseal" >/dev/null
    done
    sleep 2
    echo "Unsealed"
}

# With auto-unseal Vault unseals itself through its seal (transit Vault or KMS).
wait_auto_unseal() {
    for i in $(seq 1 30); do
        if [ "$(curl -sf $CURL_TLS "$VAULT_ADDR/v1/sys/seal-status" | jq -r '.sealed')" = "false" ]; then
            return
        fi
        sleep 1
    done
    echo "Vault is still sealed. Check that it can reach its seal (config.prod.hcl)" >&2
    exit 1
}

# A placeholder only where nothing is stored yet: never overwrite a real
# credential. cas=0 makes Vault itself refuse the write when the path exists,
# so a failed or slow read can never turn into an overwrite. The exporter
# refuses REPLACE_ME loudly rather than sending it.
write_placeholder() {
    if vault_post "/v1/secret/data/$1" "{\"options\":{\"cas\":0},\"data\":$2}" \
        | grep -q '"version"'; then
        echo "Placeholder $1 created"
    else
        echo "Placeholder $1 not written: it already exists or Vault refused"
    fi
}

# The root token sys/init wrote to a key file, or nothing.
file_root_token() {
    for FILE in "$UNSEAL_FILE" "$RECOVERY_FILE"; do
        if [ -f "$FILE" ]; then
            ROOT=$(jq -r '.root_token // empty' "$FILE")
            if [ -n "$ROOT" ]; then
                printf '%s' "$ROOT"
                return
            fi
        fi
    done
}

# Everything that needs the root token. Idempotent: it runs on first setup
# and on any later start that has a root token (an install from before the
# root token was revoked, or VAULT_BOOTSTRAP_TOKEN).
setup_with_root() {
    # ── content-external (Stage L, L11) ─────────────────────────
    # Its secret lives at content-external/*, NOT under llm/connections/*:
    # cleaner-policy and llm-orchestration-policy can read everything there,
    # and the llm-module bearer credential is this service's alone. The agent
    # token is read per use by exporter/api/config.py:fetch_llm_module_token
    # (llm-module), get_vault_secrets (Azure Blob) and
    # fetch_search_indexer_secrets (the Azure AI Search indexer), never cached.
    vault_put_policy "content-external-policy" \
'path "secret/data/content-external/*" { capabilities = ["read"] }
path "secret/data/blob/connections/azure_blob/content" { capabilities = ["read"] }
path "secret/metadata/blob/connections/azure_blob/content" { capabilities = ["read"] }
path "secret/data/encryption/*" { capabilities = ["deny"] }
path "secret/data/llm/*" { capabilities = ["deny"] }
path "auth/token/renew-self" { capabilities = ["update"] }
path "auth/token/lookup-self" { capabilities = ["read"] }'

    vault_post "/v1/auth/approle/role/content-external-service" \
        '{"token_policies":["content-external-policy"],"token_no_default_policy":true,"token_ttl":"1h","token_max_ttl":"4h","secret_id_ttl":"24h","secret_id_num_uses":0}' >/dev/null

    write_placeholder "content-external/llm_module" '{"token":"REPLACE_ME"}'
    write_placeholder "blob/connections/azure_blob/content" \
        '{"account_url":"https://REPLACE_ME.blob.core.windows.net","account_key":"REPLACE_ME"}'
    # The Azure AI Search indexer over the content container: the service's
    # name (not its URL), the indexer's name, and an admin key (a query key
    # cannot run an indexer). Read by
    # exporter/api/config.py:fetch_search_indexer_secrets, only when
    # AZURE_SEARCH_VAULT_SECRET_PATH points here; already covered by
    # content-external-policy's content-external/*.
    write_placeholder "content-external/azure_search" \
        '{"service_name":"REPLACE_ME","indexer_name":"REPLACE_ME","admin_key":"REPLACE_ME"}'

    # ── vault-init's own token ──────────────────────────────────
    # On later starts vault-init only hands out AppRole credentials, so its
    # token may do that and nothing else: no policy writes, which would let
    # it grant itself more. Periodic: each start renews it, and it expires
    # only after 30 days without a start.
    INIT_POLICY='path "auth/token/renew-self" { capabilities = ["update"] }'
    for ENTRY in $ROLES; do
        RNAME="${ENTRY#*:}"
        INIT_POLICY="$INIT_POLICY
path \"auth/approle/role/$RNAME/role-id\" { capabilities = [\"read\"] }
path \"auth/approle/role/$RNAME/secret-id\" { capabilities = [\"update\"] }"
    done
    vault_put_policy "ckb-init-policy" "$INIT_POLICY"

    # A token from an earlier setup would stay valid beside the new one.
    if [ -s "$INIT_TOKEN_FILE" ]; then
        vault_post "/v1/auth/token/revoke" \
            "$(jq -n --arg t "$(cat "$INIT_TOKEN_FILE")" '{token: $t}')" >/dev/null
    fi

    INIT_TOKEN=$(vault_post "/v1/auth/token/create-orphan" \
        '{"policies":["ckb-init-policy"],"no_default_policy":true,"period":"720h","display_name":"ckb-vault-init"}' \
        | jq -r '.auth.client_token // empty')
    if [ -z "$INIT_TOKEN" ]; then
        echo "Could not create vault-init's token; the root token is kept" >&2
        exit 1
    fi
    (umask 077 && printf '%s' "$INIT_TOKEN" > "$INIT_TOKEN_FILE")
    echo "vault-init token created"

    # ── revoke the root token ───────────────────────────────────
    curl -sf $CURL_TLS -X POST -H "X-Vault-Token: $TOKEN" \
        "$VAULT_ADDR/v1/auth/token/revoke-self" >/dev/null
    for FILE in "$UNSEAL_FILE" "$RECOVERY_FILE"; do
        if [ -f "$FILE" ]; then
            (umask 077 && jq 'del(.root_token)' "$FILE" > "$FILE.tmp") && mv "$FILE.tmp" "$FILE"
        fi
    done
    TOKEN="$INIT_TOKEN"
    echo "Root token revoked and removed from disk"
}

# ═══════════════════════════════════════════════════════════════

SEAL_STATUS=$(curl -sf $CURL_TLS "$VAULT_ADDR/v1/sys/seal-status" || true)
SEAL_TYPE=$(printf '%s' "$SEAL_STATUS" | jq -r '.type // empty')
INITIALIZED=$(printf '%s' "$SEAL_STATUS" | jq -r '.initialized')
if [ -z "$SEAL_TYPE" ]; then
    echo "Could not read Vault's seal status from $VAULT_ADDR" >&2
    exit 1
fi

if [ ! -f "$INIT_FLAG" ]; then

    echo "=== FIRST TIME SETUP ==="

    if [ "$SEAL_TYPE" = "shamir" ]; then
        KEY_FILE="$UNSEAL_FILE"
    else
        KEY_FILE="$RECOVERY_FILE"
    fi

    if [ "$INITIALIZED" = "true" ]; then
        # An earlier run initialised Vault and stopped before the end of setup.
        # Never call sys/init again: it would fail and the key file is the only
        # copy of the keys.
        if [ ! -s "$KEY_FILE" ]; then
            echo "Vault is already initialised, but $KEY_FILE is missing or empty." >&2
            echo "vault-init changes nothing. Restore the file, or start from empty Vault volumes." >&2
            exit 1
        fi
        echo "Vault was initialised by an earlier run; finishing its setup"
        TOKEN=$(jq -r '.root_token // empty' "$KEY_FILE")
        if [ -z "$TOKEN" ]; then
            echo "$KEY_FILE holds no root token. Make one and run: docker compose run --rm -e VAULT_BOOTSTRAP_TOKEN=<root token> vault-init" >&2
            exit 1
        fi
    else
        echo "Initializing Vault (seal: $SEAL_TYPE)..."
        if [ "$SEAL_TYPE" = "shamir" ]; then
            # Unseal keys on this volume, so a restart can unseal without anyone
            # typing them in. Fine for development; production uses auto-unseal
            # (vault/config/config.prod.hcl.example), which keeps no keys here.
            INIT_BODY='{"secret_shares":5,"secret_threshold":3}'
        else
            # Auto-unseal: Vault unseals itself. The recovery keys only authorise
            # operator tasks such as generating a new root token.
            INIT_BODY='{"recovery_shares":5,"recovery_threshold":3}'
        fi
        # Written to a temporary file first, so a failed call never empties
        # an existing key file.
        (umask 077 && curl -sf $CURL_TLS -X POST \
            -H "Content-Type: application/json" \
            -d "$INIT_BODY" \
            "$VAULT_ADDR/v1/sys/init" > "$KEY_FILE.tmp")
        mv "$KEY_FILE.tmp" "$KEY_FILE"
        TOKEN=$(jq -r '.root_token' "$KEY_FILE")
        echo "Initialized"
        if [ "$SEAL_TYPE" != "shamir" ]; then
            echo "WARNING: copy $KEY_FILE (vault-init-data volume) to a safe place and delete it there" >&2
        fi
    fi

    SEALED=$(curl -sf $CURL_TLS "$VAULT_ADDR/v1/sys/seal-status" | jq -r '.sealed')
    if [ "$SEALED" = "true" ]; then
        if [ "$SEAL_TYPE" = "shamir" ]; then
            do_unseal
        else
            wait_auto_unseal
        fi
    fi

    # Enable KV v2
    vault_post "/v1/sys/mounts/secret" '{"type":"kv","options":{"version":"2"}}' >/dev/null
    echo "KV v2 enabled"

    # Enable AppRole
    vault_post "/v1/sys/auth/approle" '{"type":"approle"}' >/dev/null
    echo "AppRole enabled"

    # ── Policies ────────────────────────────────────────────────

    vault_put_policy "gui-policy" \
'path "secret/data/encryption/public_key" { capabilities = ["read"] }
path "secret/metadata/encryption/public_key" { capabilities = ["read"] }
path "secret/data/encryption/private_key" { capabilities = ["deny"] }
path "secret/data/llm/*" { capabilities = ["deny"] }
path "secret/data/embeddings/*" { capabilities = ["deny"] }'

    vault_put_policy "cron-manager-policy" \
'path "secret/data/encryption/public_key" { capabilities = ["read"] }
path "secret/metadata/encryption/public_key" { capabilities = ["read"] }
path "secret/data/encryption/private_key" { capabilities = ["read"] }
path "secret/metadata/encryption/private_key" { capabilities = ["read"] }
path "secret/data/llm/connections/*" { capabilities = ["create","read","update","delete"] }
path "secret/metadata/llm/connections/*" { capabilities = ["read","list","delete"] }
path "secret/data/embeddings/connections/*" { capabilities = ["create","read","update","delete"] }
path "secret/metadata/embeddings/connections/*" { capabilities = ["read","list","delete"] }
path "auth/token/lookup-self" { capabilities = ["read"] }'

    vault_put_policy "llm-orchestration-policy" \
'path "secret/data/llm/connections/*" { capabilities = ["read","list"] }
path "secret/metadata/llm/connections/*" { capabilities = ["read","list"] }
path "secret/data/embeddings/connections/*" { capabilities = ["read","list"] }
path "secret/metadata/embeddings/connections/*" { capabilities = ["read","list"] }
path "secret/data/encryption/*" { capabilities = ["deny"] }
path "auth/token/lookup-self" { capabilities = ["read"] }'

    vault_put_policy "cleaner-policy" \
'path "secret/data/llm/connections/*" { capabilities = ["read","list"] }
path "secret/metadata/llm/connections/*" { capabilities = ["read","list"] }
path "secret/data/encryption/*" { capabilities = ["deny"] }
path "auth/token/lookup-self" { capabilities = ["read"] }'

    # ── AppRoles ─────────────────────────────────────────────────

    vault_post "/v1/auth/approle/role/gui-service" \
        '{"token_policies":["gui-policy"],"token_no_default_policy":true,"token_ttl":"15m","token_max_ttl":"1h","secret_id_ttl":"24h","secret_id_num_uses":0}' >/dev/null
    vault_post "/v1/auth/approle/role/cron-manager-service" \
        '{"token_policies":["cron-manager-policy"],"token_no_default_policy":true,"token_ttl":"30m","token_max_ttl":"8h","secret_id_ttl":"24h","secret_id_num_uses":0}' >/dev/null
    vault_post "/v1/auth/approle/role/llm-orchestration-service" \
        '{"token_policies":["llm-orchestration-policy"],"token_no_default_policy":true,"token_ttl":"1h","token_max_ttl":"24h","secret_id_ttl":"24h","secret_id_num_uses":0}' >/dev/null
    vault_post "/v1/auth/approle/role/cleaner-service" \
        '{"token_policies":["cleaner-policy"],"token_no_default_policy":true,"token_ttl":"1h","token_max_ttl":"4h","secret_id_ttl":"24h","secret_id_num_uses":0}' >/dev/null
    echo "AppRoles created"

    # ── Placeholder secret ───────────────────────────────────────

    write_placeholder "llm/connections/azure_openai/cleaner" \
        '{"api_key":"REPLACE_ME","endpoint":"https://REPLACE_ME.openai.azure.com/","deployment":"gpt-4o-mini","api_version":"2024-02-01"}'

    touch "$INIT_FLAG"
    echo "=== First time setup complete ==="

else

    echo "=== SUBSEQUENT DEPLOYMENT ==="

    SEALED=$(curl -sf $CURL_TLS "$VAULT_ADDR/v1/sys/seal-status" | jq -r '.sealed')
    if [ "$SEALED" = "false" ]; then
        echo "Already unsealed"
    elif [ "$SEALED" != "true" ]; then
        echo "Could not read Vault's seal status from $VAULT_ADDR" >&2
        exit 1
    elif [ "$SEAL_TYPE" = "shamir" ]; then
        do_unseal
    else
        echo "Waiting for auto-unseal..."
        wait_auto_unseal
        echo "Unsealed"
    fi
fi

# ═══════════════════════════════════════════════════════════════

# A root token: the key file's first (set on first setup), then
# VAULT_BOOTSTRAP_TOKEN. One Vault refuses (already revoked) is skipped.
ROOT=""
FILE_ROOT=$(file_root_token)
for CANDIDATE in "$FILE_ROOT" "$VAULT_BOOTSTRAP_TOKEN"; do
    if [ -z "$CANDIDATE" ]; then
        continue
    fi
    if curl -sf $CURL_TLS -H "X-Vault-Token: $CANDIDATE" \
        "$VAULT_ADDR/v1/auth/token/lookup-self" >/dev/null; then
        ROOT="$CANDIDATE"
        break
    fi
    if [ "$CANDIDATE" = "$FILE_ROOT" ]; then
        echo "WARNING: Vault refused the root token in the key file, so it is ignored." >&2
    else
        echo "WARNING: Vault refused VAULT_BOOTSTRAP_TOKEN (already revoked?), so it is ignored." >&2
        echo "Remove it from .env or the shell; pass it only with 'docker compose run -e'." >&2
    fi
done
if [ -n "$ROOT" ]; then
    TOKEN="$ROOT"
    setup_with_root
else
    if [ ! -s "$INIT_TOKEN_FILE" ]; then
        echo "No root token and no vault-init token. Generate a root token (vault operator generate-root)" >&2
        echo "and run: docker compose run --rm -e VAULT_BOOTSTRAP_TOKEN=<root token> vault-init" >&2
        exit 1
    fi
    TOKEN=$(cat "$INIT_TOKEN_FILE")
    if ! curl -sf $CURL_TLS -X POST -H "X-Vault-Token: $TOKEN" \
        "$VAULT_ADDR/v1/auth/token/renew-self" >/dev/null; then
        echo "vault-init's token has expired or was revoked. Generate a root token (vault operator generate-root)" >&2
        echo "and run: docker compose run --rm -e VAULT_BOOTSTRAP_TOKEN=<root token> vault-init" >&2
        exit 1
    fi
    echo "vault-init token renewed"
fi

# ── AppRole credentials: a new secret_id on every start ─────────

mkdir -p "$CREDS"
for ENTRY in $ROLES; do
    ROLE="${ENTRY%%:*}"
    RNAME="${ENTRY#*:}"

    ROLE_ID=$(vault_get "/v1/auth/approle/role/$RNAME/role-id" | jq -r '.data.role_id // empty')
    SECRET_ID=$(vault_post "/v1/auth/approle/role/$RNAME/secret-id" '{}' | jq -r '.data.secret_id // empty')
    if [ -z "$ROLE_ID" ] || [ -z "$SECRET_ID" ]; then
        echo "Could not get credentials for $RNAME" >&2
        exit 1
    fi
    printf '%s' "$ROLE_ID" > "$CREDS/${ROLE}_role_id"
    printf '%s' "$SECRET_ID" > "$CREDS/${ROLE}_secret_id"

    chmod 640 "$CREDS/${ROLE}_role_id" "$CREDS/${ROLE}_secret_id"
    echo "Credentials written for $ROLE"
done

echo "=== Vault init complete ==="
