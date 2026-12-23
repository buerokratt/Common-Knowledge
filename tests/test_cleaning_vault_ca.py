"""cleaning's Vault read when CKB_VAULT_CACERT names a file that is not there."""

from pathlib import Path

import pytest

from api import config


def test_an_unreadable_vault_ca_bundle_is_a_runtime_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = tmp_path / "token"
    token.write_text("agent-token", encoding="utf-8")
    monkeypatch.setattr(config.settings, "ckb_vault", "https://vault.invalid:8200")
    monkeypatch.setattr(config.settings, "vault_secret_path", "llm/connections/x")
    monkeypatch.setattr(config.settings, "vault_token_path", str(token))
    monkeypatch.setattr(config.settings, "vault_cacert", str(tmp_path / "missing-ca.crt"))

    # The real requests.get: it refuses the missing CA file before connecting.
    with pytest.raises(RuntimeError, match="Failed to fetch secrets from Vault"):
        config.get_vault_secrets()
