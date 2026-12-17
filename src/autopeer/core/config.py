from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _csv_ints(value: str | list[int] | tuple[int, ...] | None) -> list[int]:
    """Parse comma-separated env values like AUTOPEER__ADMIN_ASNS=4242,4243."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [int(part.strip()) for part in value.split(",") if part.strip()]
    return [int(v) for v in value]


class Settings(BaseSettings):
    # All runtime knobs come from AUTOPEER__* environment variables or .env.
    # Nested delimiter is reserved for future grouped settings while keeping one flat class today.
    model_config = SettingsConfigDict(
        env_prefix="AUTOPEER__",
        env_nested_delimiter="__",
        env_file=".env",
        extra="ignore",
    )

    app_name: str = "iyoroynet-autopeer"
    app_env: str = "dev"
    log_level: str = "INFO"

    database_path: Path = Path("/data/autopeer/jobs.sqlite3")
    config_repo_path: Path = Path("/config-repo")

    local_inventory: str = "ansible/inventory.yml"
    production_inventory: str = "ansible/inventory.production.yml"
    sync_mode: Literal["local", "git", "deploy"] = "local"
    git_branch: str = Field(default="dev", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._/-]*$")
    embedded_worker: bool = True
    reconcile_seconds: float = Field(default=60, ge=1)
    inspect_seconds: float = Field(default=3600, ge=60)
    wireguard_secrets_file: Path | None = None
    command_timeout_seconds: int = Field(default=600, ge=1)
    # Catch stale configurations rather than silently changing deployment behavior.
    deploy_enabled: bool = False
    git_push_enabled: bool = False
    git_sync_enabled: bool = False
    allow_dirty_repo: bool = False
    git_author_name: str = "Autopeer Bot"
    git_author_email: str = "autopeer@localhost"

    auth_mode: Literal["dev-header", "oidc"] = "dev-header"
    # Admin role is configured outside the identity provider: any authenticated ASN in this
    # comma-separated allowlist receives cross-ASN operator permissions.
    # NoDecode lets the validator accept a human-friendly CSV rather than only
    # pydantic-settings' default JSON array environment representation.
    admin_asns: Annotated[list[int], NoDecode] = Field(default_factory=list)
    session_secret: str | None = None
    kioubit_domain: str | None = None
    kioubit_public_key_file: Path | None = None
    oidc_issuer: str = "https://dn42.g-load.eu"
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    oidc_client_secret_file: Path | None = None
    oidc_redirect_uri: str | None = None

    metrics_targets_file: Path | None = None
    metrics_timeout_seconds: float = 5.0
    metrics_refresh_seconds: float = Field(default=30.0, gt=0)
    metrics_max_concurrency: int = Field(default=4, ge=1, le=32)
    config_refresh_seconds: float = Field(default=30.0, gt=0)
    agent_enabled: bool = False
    agent_ca_file: Path | None = None
    agent_client_cert_file: Path | None = None
    agent_client_key_file: Path | None = None
    agent_signing_private_key_file: Path | None = None
    agent_timeout_seconds: float = Field(default=15.0, gt=0)

    @field_validator("admin_asns", mode="before")
    @classmethod
    def parse_admin_asns(cls, value: object) -> list[int]:
        return _csv_ints(value)  # type: ignore[arg-type]

    @model_validator(mode="after")
    def validate_auth_settings(self) -> Settings:
        if (
            self.agent_enabled
            or self.deploy_enabled
            or self.git_push_enabled
            or self.git_sync_enabled
            or self.allow_dirty_repo
        ):
            raise ValueError(
                "Remove legacy deployment flags and set AUTOPEER__SYNC_MODE to local, git or deploy"
            )
        if self.app_env == "prod" and self.sync_mode == "local":
            raise ValueError("Production requires git or deploy sync mode")
        if self.auth_mode == "oidc":
            if not self.session_secret:
                raise ValueError("AUTOPEER__SESSION_SECRET is required when auth_mode=oidc")
            required = {
                "AUTOPEER__OIDC_CLIENT_ID": self.oidc_client_id,
                "AUTOPEER__OIDC_REDIRECT_URI": self.oidc_redirect_uri,
            }
            missing = [name for name, value in required.items() if not value]
            if missing:
                raise ValueError(f"OIDC authentication requires: {', '.join(missing)}")
            if self.oidc_client_secret_file and not self.oidc_client_secret_file.is_file():
                raise ValueError("AUTOPEER__OIDC_CLIENT_SECRET_FILE must reference a readable file")
            if self.oidc_client_secret is not None and not self.oidc_client_secret:
                raise ValueError("AUTOPEER__OIDC_CLIENT_SECRET must not be empty")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
