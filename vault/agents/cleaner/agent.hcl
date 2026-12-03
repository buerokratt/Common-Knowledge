vault {
  # No address here: the agent reads it from VAULT_ADDR, which compose sets
  # from CKB_VAULT_ADDR so each environment can point at its own Vault.
  retry {
    num_retries = 5
  }
}

pid_file = "/agent/out/pidfile"

auto_auth {
  method "approle" {
    mount_path = "auth/approle"
    config = {
      role_id_file_path                   = "/agent/credentials/cleaner_role_id"
      secret_id_file_path                 = "/agent/credentials/cleaner_secret_id"
      remove_secret_id_file_after_reading = false
    }
  }

  # Writes a valid, auto-renewed token to a file.
  # The cleaning-server reads this file directly.
  sink "file" {
    config = {
      path = "/agent/out/token"
      mode = 0640
    }
  }
}

# Deliberately no cache, listener or api_proxy block: the agent's only job is
# to write and renew the token. Vault 1.21.3 (the image compose runs) REFUSES
# a `cache` block with no listener or template — "enabling the cache requires
# at least 1 template or 1 listener to be defined" — so the agent would exit
# at startup, no token would be written, and cleaning-server (which waits for
# this agent to be healthy) would never start. Same as vault/agents/content.
