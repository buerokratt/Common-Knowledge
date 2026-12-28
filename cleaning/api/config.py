from pathlib import Path

import requests
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_SERVICE_DIR = Path(__file__).resolve().parent.parent

# Service endpoints live in the shared constants.ini, not in code.
# Docker mounts it at /app/constants.ini; locally it is read from the repo root.
CONSTANTS_FILES = (
    _SERVICE_DIR.parent / "constants.ini",
    _SERVICE_DIR / "constants.ini",
)


class Settings(BaseSettings):
    """
    Non-sensitive bootstrapping values only.
    Secrets are fetched fresh from Vault on every call to get_vault_secrets()
    so that token rotation by Vault Agent is always respected.

    Endpoints (CKB_RUUTER_INTERNAL, CKB_VAULT) come from constants.ini.
    """

    model_config = SettingsConfigDict(env_file=CONSTANTS_FILES, extra="ignore")

    ckb_ruuter_internal: str = ""
    # Sent to Ruuter-internal in the x-ruuter-service-key header. Comes from
    # the deployment (constants.ini or the environment), never from the repo.
    cleaning_service_key: SecretStr = SecretStr("")
    # Keys of the services allowed to call this one, checked on every request
    # (api/service_keys.py). Same source; an unset key lets no one in.
    ckb_ruuter_service_key: SecretStr = SecretStr("")
    ckb_ruuter_internal_service_key: SecretStr = SecretStr("")
    languages: list[str] = ["est", "rus", "eng"]

    # Vault settings — optional so the service starts fine without them
    # when use_llm is never True.
    ckb_vault: str = ""
    vault_secret_path: str = ""
    vault_token_path: str = "/agent/out/token"
    # CA file for a Vault with TLS (VAULT_CACERT, as the Vault agents read it).
    # Empty: the system's CA store.
    vault_cacert: str = ""

    # Defaults — overridden at call time by get_vault_secrets()
    azure_openai_api_version: str = "2024-02-01"
    azure_openai_deployment: str = "gpt-5-mini"


# Singleton for non-secret config; secrets are never stored here
settings = Settings()


def ruuter_internal_headers() -> dict[str, str]:
    """This service's key for Ruuter-internal, or nothing if none is set."""
    key = settings.cleaning_service_key.get_secret_value()
    return {"x-ruuter-service-key": key} if key else {}


def _read_token() -> str:
    """Read the current token from the file Vault Agent maintains."""
    try:
        with open(settings.vault_token_path) as f:
            token = f.read().strip()
    except OSError as e:
        raise RuntimeError(
            f"Could not read Vault token from {settings.vault_token_path}: {e}"
        ) from e
    if not token:
        raise RuntimeError(f"Vault token file {settings.vault_token_path} is empty")
    return token


class VaultSecrets:
    """Holds secrets fetched from Vault. Not cached — fetched per task."""

    def __init__(
        self, api_key: SecretStr, endpoint: str, api_version: str, deployment: str
    ) -> None:
        self.azure_openai_api_key: SecretStr = api_key
        self.azure_openai_endpoint: str = endpoint
        self.azure_openai_api_version: str = api_version
        self.azure_openai_deployment: str = deployment


def get_vault_secrets() -> VaultSecrets:
    """
    Fetch secrets from Vault using the current token.
    Called once per task so token rotation is always reflected.
    Raises RuntimeError on any misconfiguration — callers must handle this
    and must NOT call this function when use_llm is False.
    """
    if not settings.ckb_vault or not settings.vault_secret_path:
        raise RuntimeError(
            "CKB_VAULT and VAULT_SECRET_PATH must be set when use_llm is True"
        )

    token = _read_token()
    url = f"{settings.ckb_vault}/v1/secret/data/{settings.vault_secret_path}"

    try:
        response = requests.get(
            url,
            headers={"X-Vault-Token": token},
            timeout=10,
            verify=settings.vault_cacert or True,
        )
        response.raise_for_status()
    # OSError as well: requests raises it, not a RequestException, for a CA
    # bundle (CKB_VAULT_CACERT) it cannot read.
    except (requests.RequestException, OSError) as e:
        raise RuntimeError(f"Failed to fetch secrets from Vault at {url}: {e}") from e

    try:
        data: dict = response.json()["data"]["data"]
    except (KeyError, ValueError) as e:
        raise RuntimeError(f"Unexpected Vault response structure: {e}") from e

    api_key_raw = data.get("api_key")
    endpoint_raw = data.get("endpoint")

    if not isinstance(api_key_raw, str) or not api_key_raw.strip():
        raise RuntimeError("Vault secret 'api_key' is missing or empty")
    if not isinstance(endpoint_raw, str) or not endpoint_raw.strip():
        raise RuntimeError("Vault secret 'endpoint' is missing or empty")

    placeholder_marker = "REPLACE_ME"
    if placeholder_marker in api_key_raw or placeholder_marker in endpoint_raw:
        raise RuntimeError(
            "Vault secrets contain placeholder values (e.g. 'REPLACE_ME'); "
            "ensure real credentials are stored in Vault."
        )

    return VaultSecrets(
        api_key=SecretStr(api_key_raw.strip()),
        endpoint=endpoint_raw.strip(),
        api_version=data.get("api_version", settings.azure_openai_api_version),
        deployment=data.get("deployment", settings.azure_openai_deployment),
    )
