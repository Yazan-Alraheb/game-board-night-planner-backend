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
        # A blank line such as "RESEND_API_KEY=" in .env must count as not configured.
        has_api_key = (
            self.resend_api_key is not None
            and bool(self.resend_api_key.get_secret_value().strip())
        )
        return has_api_key and bool(self.email_from and self.email_from.strip())


@lru_cache(maxsize=1)
def get_email_settings() -> EmailSettings:
    return EmailSettings()
