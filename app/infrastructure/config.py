from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SERVICE_TOKEN_MIN_LENGTH = 32
SERVICE_TOKEN_BLACKLIST = frozenset(
    {
        "changeme-use-a-long-random-service-token",
        "changeme",
        "secret",
        "your-256-bit-secret",
    }
)


class Settings(BaseSettings):
    """Runtime configuration. Env var names are uppercase."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Application metadata ---
    app_name: str = "ledger-service"
    app_version: str = "0.1.0"
    environment: Literal["development", "production"] = "development"
    debug: bool = False
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    # --- Database (ledger_db is provisioned by banking-infra) ---
    ledger_db_host: str = "127.0.0.1"
    ledger_db_port: int = 5432
    ledger_db_name: str = "ledger_db"
    ledger_db_user: str = "ledger_user"
    ledger_db_password: str

    # --- Account lifecycle events over Kafka (CONTRACT-C) ---
    # The ledger consumes Account Service's account events and announces its
    # own. Gates both background workers (tests and CI run with them off).
    kafka_bootstrap_servers: str = "127.0.0.1:9092"
    events_enabled: bool = True
    outbox_poll_interval_seconds: float = Field(default=2.0, gt=0)

    # --- Delivering events reliably ---
    # An event whose handling fails is delivered again, waiting a little
    # longer each time: the wait starts at EVENT_RETRY_BACKOFF_SECONDS and
    # doubles with every attempt. After EVENT_DELIVERY_ATTEMPTS deliveries the
    # ledger gives up and dead-letters the message: it is kept whole, and
    # replayed once its cause is fixed. An event the ledger can never process
    # is dead-lettered at once.
    event_delivery_attempts: int = Field(default=6, ge=1)
    event_retry_backoff_seconds: float = Field(default=1.0, gt=0)

    # --- Reconciliation and the operational metrics ---
    # The ledger's records are compared with each other every
    # RECONCILIATION_INTERVAL_SECONDS, and the report is kept for the metrics;
    # the first run is before the service answers. Each run reads the whole
    # journal, so a large ledger wants a longer interval.
    # RECONCILIATION_ENABLED=false switches the periodic pass off (the
    # reconciliation endpoint still runs one on demand).
    reconciliation_enabled: bool = True
    reconciliation_interval_seconds: float = Field(default=60.0, gt=0)

    # --- Reservations (holds): the periodic expiry sweep ---
    # Holds are also ended lazily by every write on their account; the sweep
    # exists for accounts nothing else touches. Gates the lifespan task
    # (tests and CI can run without it).
    reservation_sweep_enabled: bool = True
    reservation_sweep_interval_seconds: float = Field(default=30.0, gt=0)

    # --- Service-to-service authentication (v1 shared token) ---
    # Presented by internal callers (Transfer) as the X-Service-Token
    # header; must match Transfer's LEDGER_SERVICE_TOKEN.
    service_token: str

    @field_validator("service_token")
    @classmethod
    def _service_token_strong_enough(cls, value: str) -> str:
        if len(value) < SERVICE_TOKEN_MIN_LENGTH:
            raise ValueError(
                f"service_token must be at least {SERVICE_TOKEN_MIN_LENGTH}"
                " characters long"
            )
        if value.lower() in SERVICE_TOKEN_BLACKLIST:
            raise ValueError(
                "service_token is a publicly known example value; set a real secret"
            )
        return value

    @model_validator(mode="after")
    def _reject_debug_in_production(self) -> Settings:
        if self.environment == "production" and self.debug:
            raise ValueError("debug=True is rejected in production mode")
        return self
