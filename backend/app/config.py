"""12-factor configuration — every knob comes from the environment.

The database host is deliberately NOT hard-coded: each per-client server points
at its own database, so the chart templates ``DB_HOST`` from the client index
(see ``charts/server``).
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False)

    # Database connection — supplied per-stack by the Helm chart.
    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "items"
    db_user: str = "items"
    db_password: str = "items"
    db_pool_size: int = 5

    # Bound the /readyz DB ping so it fails fast (and loud) on an unreachable DB
    # rather than hanging to the kubelet probe deadline. Keep it below the
    # readiness probe's timeoutSeconds so the 503 is actually returned.
    readyz_db_timeout_s: float = 2.0

    log_level: str = "info"

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.db_user}:{self.db_password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )


settings = Settings()
