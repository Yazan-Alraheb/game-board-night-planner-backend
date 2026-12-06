from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class EmailSettings(BaseSettings):
    # Both are optional so the app (and the tests) still start without email set up.
    resend_api_key: SecretStr | None = None
    email_from: str | None = None
    # Public address of the website, used for the link inside the email.
    frontend_url: str = "http://localhost:3000"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def is_configured(self) -> bool:
        return self.resend_api_key is not None and bool(self.email_from)


@lru_cache(maxsize=1)
def get_email_settings() -> EmailSettings:
    return EmailSettings()