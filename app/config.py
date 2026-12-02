import os
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All settings, from environment variables (and `.env` in dev) or from secret files.

    The app refuses to start unless every setting without a default is present. Secrets are SecretStr, so a logged
    or printed Settings never shows them: read one with `.get_secret_value()` where it's sent.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # The controller's own Postgres: plans, runs, alerts, audit. Never shared with sharpstack.
    database_url: str
    db_pool_size: int = 5
    db_max_overflow: int = 10

    # NetBox, the intent source (pinned to 4.7, like sharpstack).
    netbox_url: str
    netbox_token: SecretStr = Field(min_length=1)
    # Shared with NetBox's webhook for the event rules, which signs every call with it (X-Hook-Signature).
    netbox_webhook_secret: SecretStr = Field(min_length=16)

    # The RouterOS service account, the same on every core and leaf (docs/07-security-and-observability.md), and the
    # CA the bootstraps issued the devices' certificates from.
    routeros_username: str
    routeros_password: SecretStr = Field(min_length=1)
    routeros_ca_file: str

    # The JSON API's bearer token. It only reads: every change needs a person logged in through Kanidm.
    api_token: SecretStr = Field(min_length=16)

    # Kanidm OIDC (docs/07-security-and-observability.md#users): the issuer, sharpwire's OAuth2 client, and where
    # sharpwire is reached, for the redirect URI ({public_url}/auth/callback) and the cookie's Secure flag.
    oidc_issuer: str
    oidc_client_id: str
    oidc_client_secret: SecretStr = Field(min_length=1)
    public_url: str
    # The reverse proxies whose X-Real-IP header is believed (addresses or networks, comma-separated). A request from
    # anywhere else is recorded with its socket address.
    trusted_proxies: str = "127.0.0.1,::1"
    # Members of this Kanidm group can log in and do everything (one role in v1).
    oidc_group: str = "sharpwire"
    # A login lasts this long; then the person logs in again.
    session_hours: int = 12

    @field_validator("netbox_url", "oidc_issuer", "public_url")
    @classmethod
    def _https(cls, value: str, info: ValidationInfo) -> str:
        """Each carries a secret (the NetBox token, the client secret, the session cookie, which is Secure only over
        HTTPS): plain HTTP is for this machine only."""
        parts = urlsplit(value)
        if parts.scheme != "https" and not (
            parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
        ):
            name = (info.field_name or "").upper()
            raise ValueError(f"{name} must be https://, or http:// on localhost for development.")
        return value

    @property
    def secure_cookies(self) -> bool:
        """Behind HTTPS: cookies are Secure and responses carry HSTS."""
        return self.public_url.startswith("https://")

    # Every target is planned this often (docs/06-drift-and-approvals.md), and a NetBox change waits this long for
    # the changes that follow it before the reconcile it triggers runs.
    reconcile_interval_seconds: int = 300
    netbox_debounce_seconds: int = 10
    # A target that hasn't been planned in this many intervals raises "reconcile overdue".
    reconcile_overdue_intervals: int = 3
    # How long a job's lease lasts. A live worker renews it while the job runs; one not renewed in time belongs to a
    # dead worker, and the job is failed (the schedule queues the work again).
    job_lease_seconds: int = 900


def secrets_dir() -> str | None:
    """Where secret files are mounted, one file per setting, named after it (v1 credential storage).

    SHARPWIRE_SECRETS_DIR wins (e.g. /run/secrets with Docker secrets); otherwise systemd's
    CREDENTIALS_DIRECTORY, set when the unit uses LoadCredential=. None means environment only.
    """
    return os.environ.get("SHARPWIRE_SECRETS_DIR") or os.environ.get("CREDENTIALS_DIRECTORY")


@lru_cache
def get_settings() -> Settings:
    directory = secrets_dir()
    # With secret files there's no `.env`: it would outrank them, and a stray one must not replace a mounted secret.
    return Settings(_secrets_dir=directory, _env_file=None if directory else ".env")
