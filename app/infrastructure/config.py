"""Runtime configuration: every setting the service reads, and the rules each must satisfy."""

import json
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.application.ledger.authorization import Scope

#: What a service token looks like. Only letters, digits, ``-`` and ``_``:
#: such a value is written unchanged wherever it goes — a header, a ``.env``
#: file, a JSON object — where a space, a quote or a ``#`` would be cut.
SERVICE_TOKEN_PATTERN = r"[A-Za-z0-9_-]{32,128}"
#: A deployment that calls itself production owes its services longer secrets.
PRODUCTION_SERVICE_TOKEN_MIN_LENGTH = 48
#: Tokens that were printed as examples, and may have been copied as they are.
SERVICE_TOKEN_BLACKLIST = frozenset({"changeme-use-a-long-random-service-token"})

#: What a service is called in the configuration: lowercase, with ``-``.
ServiceName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{1,63}$")]


class ServiceCredential(BaseModel):
    """One service's own secret, and what the service may do."""

    model_config = ConfigDict(frozen=True)

    #: A secret, kept out of every repr.
    token: SecretStr
    scopes: frozenset[Scope]

    @field_validator("token")
    @classmethod
    def _token_is_a_real_secret(cls, token: SecretStr) -> SecretStr:
        secret = token.get_secret_value()
        if not re.fullmatch(SERVICE_TOKEN_PATTERN, secret):
            raise ValueError(
                "a service token is 32 to 128 characters of letters, digits, '-' and '_';"
                " generate one with: openssl rand -hex 32"
            )
        if secret.lower() in SERVICE_TOKEN_BLACKLIST:
            raise ValueError("a service token is a publicly known example value; set a real secret")
        return token

    @field_validator("scopes")
    @classmethod
    def _holds_a_scope(cls, scopes: frozenset[Scope]) -> frozenset[Scope]:
        if not scopes:
            raise ValueError("a service holds at least one scope")
        return scopes


#: How the calling services are read: one JSON object, service name → credential.
_SERVICES = TypeAdapter(dict[ServiceName, ServiceCredential])


def _described(error: ValidationError) -> str:
    """What was wrong with which service — never the value that was wrong (it holds secrets)."""
    return "; ".join(_one_of(issue) for issue in error.errors())


def _one_of(issue: dict) -> str:
    where = [str(part) for part in issue["loc"] if part != "[key]"]  # the service's own name
    what = issue["msg"].removeprefix("Value error, ")
    return f"service {'.'.join(where)}: {what}" if where else what


class Settings(BaseSettings):
    """Runtime configuration. Env var names are uppercase."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        # What was given is not repeated in an error: SERVICE_TOKENS is
        # among it, and a database password. The error names the setting and
        # the rule it broke, which is all an operator needs.
        hide_input_in_errors=True,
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

    # --- Tracing (banking-observability, docs/standards/traces.md) ---
    # Where the service's spans are sent: the Collector's OTLP/HTTP endpoint, a
    # base URL over HTTP or HTTPS — `/v1/traces` is added to it. Unset or empty,
    # no span is made, and a request's line carries no trace's id.
    otel_exporter_otlp_endpoint: str | None = None

    # --- Service-to-service authentication and authorization ---
    # Each service that calls the ledger has a secret of its own, sent as the
    # X-Service-Token header, and a set of scopes saying what it may do.
    # SERVICE_TOKENS is one JSON object on a single line, not wrapped in
    # quotes (see .env.example):
    #   {"transfer-service": {"token": "<secret>", "scopes":
    #    ["accounts:read", "transfers:write"]}, ...}
    # The secret says which service is calling; the scopes say what it may do,
    # and a valid secret alone authorizes nothing. A service named in the
    # environment and in the .env file twice is the one the environment
    # describes.
    #: The raw JSON: kept as it came, so that the environment's value replaces
    #: the file's instead of being merged into it. In no repr, in no dump.
    service_tokens: str = Field(repr=False, exclude=True)

    _services: dict[str, ServiceCredential] = PrivateAttr(init=False)

    @field_validator("otel_exporter_otlp_endpoint")
    @classmethod
    def _the_endpoint_is_an_address(cls, endpoint: str | None) -> str | None:
        """Over HTTP or HTTPS, to a host, and an address alone: no user name, no query, no fragment.

        Empty is as unset. What was given is not repeated in the error: an
        address can hold a credential in its user name.
        """
        if endpoint is None or not endpoint.strip():
            return None
        try:
            parsed = urlsplit(endpoint)
        except ValueError:
            parsed = None
        if (
            parsed is None
            or parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "OTEL_EXPORTER_OTLP_ENDPOINT is a base URL over http or https, to a host, with no user"
                " name, query or fragment: http://127.0.0.1:4318"
            ) from None
        return endpoint.strip()

    @model_validator(mode="after")
    def _the_services_are_read(self) -> Settings:
        try:
            raw = json.loads(self.service_tokens)
        except ValueError as error:
            raise ValueError(
                "SERVICE_TOKENS is not JSON: it must be one JSON object, written on a single"
                " line and not wrapped in quotes"
            ) from error
        try:
            services = _SERVICES.validate_python(raw)
        except ValidationError as error:
            # The refused value is not repeated: it holds every secret.
            raise ValueError(_described(error)) from None
        if not services:
            raise ValueError("SERVICE_TOKENS names at least one calling service")
        holder_of: dict[str, str] = {}
        for name, credential in services.items():
            secret = credential.token.get_secret_value()
            if secret in holder_of:
                # Which service is calling could not be told from the token.
                raise ValueError(
                    f"services {holder_of[secret]!r} and {name!r} share a token:"
                    " a token names exactly one service"
                )
            holder_of[secret] = name
        if self.environment == "production":
            if self.debug:
                raise ValueError("debug=True is rejected in production mode")
            for name, credential in services.items():
                length = len(credential.token.get_secret_value())
                if length < PRODUCTION_SERVICE_TOKEN_MIN_LENGTH:
                    raise ValueError(
                        f"the token of service {name!r} is {length} characters long;"
                        f" production wants at least {PRODUCTION_SERVICE_TOKEN_MIN_LENGTH}"
                    )
        self._services = services
        return self

    @property
    def services(self) -> dict[str, ServiceCredential]:
        """The services that may call the ledger, each with its secret and its scopes."""
        return self._services
