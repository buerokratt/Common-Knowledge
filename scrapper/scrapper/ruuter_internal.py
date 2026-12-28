"""Headers for calls to CKB's Ruuter-internal.

The key is read here rather than in settings.py: Scrapy turns every
upper-case name in settings.py into a crawler setting, and the key should
not be one.
"""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from scrapper.settings import CONSTANTS_FILES


class _ServiceKey(BaseSettings):
    model_config = SettingsConfigDict(env_file=CONSTANTS_FILES, extra="ignore")

    # Sent in the x-ruuter-service-key header. Comes from the deployment
    # (constants.ini or the environment), never from the repo.
    scrapper_service_key: SecretStr = SecretStr("")


_SERVICE_KEY = _ServiceKey().scrapper_service_key


def ruuter_internal_headers() -> dict[str, str]:
    """This service's key for Ruuter-internal, or nothing if none is set."""
    key = _SERVICE_KEY.get_secret_value()
    return {"x-ruuter-service-key": key} if key else {}
