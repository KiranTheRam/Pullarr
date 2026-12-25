import secrets
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def parse_browser_origin(value: str) -> SplitResult | None:
    if any(c.isspace() or ord(c) < 32 or c in "\\?#*%" for c in value):
        return None
    try:
        origin = urlsplit(value)
        port = origin.port
    except ValueError:
        return None
    if (origin.scheme not in {"http", "https"} or not origin.hostname or origin.path
            or origin.username is not None or port == 0 or origin.netloc.endswith(":")):
        return None
    return origin


class AppConfig(BaseSettings):
    """Process-level configuration (env vars / .env). Runtime-editable
    settings (qBittorrent creds, naming, etc.) live in the Settings table."""

    model_config = SettingsConfigDict(
        env_prefix="PULLARR_", env_file=".env", extra="ignore",
        env_ignore_empty=True, hide_input_in_errors=True,
    )

    data_dir: Path = Path("data")
    host: str = "0.0.0.0"
    port: int = 6997
    log_level: str = "INFO"
    # When unset, an API key is generated on first run and stored in data_dir/api_key
    api_key: str | None = None
    # WAL requires a local data_dir; disable before using NFS/SMB storage.
    sqlite_wal: bool = True
    # Optional environment-managed browser login. Otherwise set up in browser.
    allow_unauthenticated_browser: bool = False
    auth_username: str = ""
    auth_password: SecretStr = SecretStr("")
    # Suwayomi's address while none is saved in the settings. Compose sets it
    # to its optional container, which may not be running.
    suwayomi_url: str = ""
    # Additional exact DNS names (JSON array); IP literals and localhost work
    # without configuration. Never infer trusted hosts from forwarded headers.
    allowed_hosts: list[str] = []
    # Exact public origins for proxies that rewrite Host.
    browser_origins: list[str] = []

    @model_validator(mode="after")
    def validate_security(self):
        if bool(self.auth_username) != bool(self.auth_password.get_secret_value()):
            raise ValueError("Set both PULLARR_AUTH_USERNAME and PULLARR_AUTH_PASSWORD, or neither")
        if ":" in self.auth_username:
            raise ValueError("PULLARR_AUTH_USERNAME cannot contain a colon")
        for host in self.allowed_hosts:
            if not host or any(c in host for c in "/:*?@#[]\\") or host != host.strip():
                raise ValueError("PULLARR_ALLOWED_HOSTS must contain exact DNS names without ports or wildcards")
        if self.suwayomi_url:
            address = urlsplit(self.suwayomi_url)
            if address.scheme not in {"http", "https"} or not address.hostname or address.username:
                raise ValueError("PULLARR_SUWAYOMI_URL must be an http(s) address without credentials")
        origins = []
        for value in self.browser_origins:
            origin = parse_browser_origin(value)
            if origin is None:
                raise ValueError("PULLARR_BROWSER_ORIGINS must contain exact HTTP(S) origins without paths")
            origins.append(origin.geturl().lower())
        self.browser_origins = origins
        return self

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pullarr.db"

    @property
    def db_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.db_path}"

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        key_file = self.data_dir / "api_key"
        if key_file.exists():
            return key_file.read_text().strip()
        key = secrets.token_hex(16)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        key_file.write_text(key)
        return key


config = AppConfig()
