"""Config fail-fast rules — no database needed.

``Settings`` is built here without any ``.env`` file, except where a test
writes one of its own: each rule must hold for what the test gives, whatever
the developer's ``.env`` says (it holds real secrets).
"""

import json
import traceback
from pathlib import Path

import pytest
from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError

from app.application.ledger.authorization import Scope
from app.infrastructure.config import PRODUCTION_SERVICE_TOKEN_MIN_LENGTH, Settings

LONG = "a" * PRODUCTION_SERVICE_TOKEN_MIN_LENGTH  # long enough for production
ONE = {"token": LONG, "scopes": [Scope.ACCOUNTS_READ]}
LENDING = {"token": "b" * PRODUCTION_SERVICE_TOKEN_MIN_LENGTH, "scopes": [Scope.LOANS_WRITE]}
VALID = {"ledger_db_password": "irrelevant-for-unit-tests"}
NOT_A_TOKEN = "32 to 128 characters of letters, digits"
EXAMPLE = Path(__file__).parents[2] / ".env.example"


@pytest.fixture(autouse=True)
def no_services_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another suite's conftest may name its services in the environment; these
    rules must hold for what the test itself gives."""
    monkeypatch.delenv("SERVICE_TOKENS", raising=False)


def _services(**services) -> str:
    """The credentials of ``services``, as SERVICE_TOKENS is written."""
    return json.dumps(services)


def _settings(**changes) -> Settings:
    return Settings(_env_file=None, **{**VALID, **changes})


def _from_the_environment() -> Settings:
    return Settings(_env_file=None, **VALID)


def _env_file(tmp_path, content: str):
    path = tmp_path / ".env"
    path.write_text(content, encoding="utf-8")
    return path


def test_accepts_valid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Another suite's conftest may point the environment at its scratch
    # database; the defaults under test must not depend on that.
    monkeypatch.delenv("LEDGER_DB_NAME", raising=False)
    settings = _settings(service_tokens=_services(**{"transfer-service": ONE}))

    assert settings.ledger_db_name == "ledger_db"
    assert settings.debug is False  # safe default (audit finding C1 lesson)
    assert settings.services["transfer-service"].scopes == frozenset({Scope.ACCOUNTS_READ})


class TestWhereTheServicesAreReadFrom:
    def test_the_services_are_read_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "SERVICE_TOKENS", _services(**{"transfer-service": ONE, "lending-service": LENDING})
        )

        settings = _from_the_environment()

        assert sorted(settings.services) == ["lending-service", "transfer-service"]
        assert settings.services["lending-service"].scopes == frozenset({Scope.LOANS_WRITE})

    def test_the_env_file_is_read_when_the_environment_says_nothing(self, tmp_path) -> None:
        written = _services(**{"transfer-service": ONE, "lending-service": LENDING})

        settings = Settings(_env_file=_env_file(tmp_path, f"SERVICE_TOKENS={written}\n"), **VALID)

        assert sorted(settings.services) == ["lending-service", "transfer-service"]

    def test_the_environment_replaces_what_the_env_file_says_it_is_not_merged_into_it(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A deployment overrides a file with the environment. A service that
        was taken away must be gone: a merged value would keep letting it in."""
        written = _services(**{"transfer-service": ONE, "lending-service": LENDING})
        monkeypatch.setenv("SERVICE_TOKENS", _services(**{"lending-service": LENDING}))

        settings = Settings(_env_file=_env_file(tmp_path, f"SERVICE_TOKENS={written}\n"), **VALID)

        assert sorted(settings.services) == ["lending-service"]

    def test_the_single_shared_token_of_earlier_versions_no_longer_configures_anything(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SERVICE_TOKEN", LONG)

        with pytest.raises(ValidationError, match="service_tokens\n  Field required"):
            _from_the_environment()


class TestWhatServiceTokensMustLookLike:
    def test_a_ledger_no_service_may_call_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="names at least one calling service"):
            _settings(service_tokens="{}")

    @pytest.mark.parametrize(
        ("written", "message"),
        [
            ("", "is not JSON"),
            ("not json at all", "is not JSON"),
            ('"{"a": 1}"', "is not JSON"),  # wrapped in quotes
            ("[]", "Input should be a valid dictionary"),
        ],
    )
    def test_it_is_one_json_object_on_a_single_line(self, written: str, message: str) -> None:
        with pytest.raises(ValidationError, match=message):
            _settings(service_tokens=written)

    @pytest.mark.parametrize(
        "token",
        [
            "short-token",
            "a" * 129,
            "a" * 20 + " " + "a" * 20,
            # An env file reads these as something else: a comment, a quote, a variable.
            "a" * 20 + "#" + "a" * 20,
            "a" * 20 + '"' + "b" * 20,
            "a" * 20 + "$" + "b" * 20,
            # A header carries nothing but latin-1.
            "é" * 40,
        ],
        ids=["too short", "too long", "a space", "a hash", "a quote", "a dollar sign", "not ASCII"],
    )
    def test_a_token_survives_every_place_it_is_written(self, token: str) -> None:
        with pytest.raises(ValidationError, match=NOT_A_TOKEN):
            _settings(service_tokens=_services(**{"svc-one": {**ONE, "token": token}}))

    def test_rejects_an_example_token(self) -> None:
        with pytest.raises(ValidationError, match="publicly known example"):
            _settings(
                service_tokens=_services(
                    **{"svc-one": {**ONE, "token": "changeme-use-a-long-random-service-token"}}
                )
            )

    def test_development_takes_32_characters_and_production_takes_48(self) -> None:
        thirty_two = {**ONE, "token": "c" * 32}

        assert sorted(_settings(service_tokens=_services(**{"svc-one": thirty_two})).services) == [
            "svc-one"
        ]
        with pytest.raises(
            ValidationError,
            match=f"production wants at least {PRODUCTION_SERVICE_TOKEN_MIN_LENGTH}",
        ):
            _settings(service_tokens=_services(**{"svc-one": thirty_two}), environment="production")


class TestWhatAServiceMayDo:
    def test_two_services_may_not_share_a_token(self) -> None:
        """Which service is calling is read from the token: it must name exactly one."""
        with pytest.raises(ValidationError, match="'svc-one' and 'svc-two' share a token"):
            _settings(service_tokens=_services(**{"svc-one": ONE, "svc-two": ONE}))

    def test_a_service_holds_at_least_one_scope(self) -> None:
        with pytest.raises(
            ValidationError, match="service svc-one.scopes: a service holds at least one scope"
        ):
            _settings(service_tokens=_services(**{"svc-one": {**ONE, "scopes": []}}))

    def test_an_unknown_scope_is_refused(self) -> None:
        with pytest.raises(
            ValidationError, match="service svc-one.scopes.0: Input should be 'accounts:read'"
        ):
            _settings(
                service_tokens=_services(**{"svc-one": {**ONE, "scopes": ["accounts:write"]}})
            )

    def test_a_service_is_named_in_lower_case(self) -> None:
        with pytest.raises(
            ValidationError, match=r"service Transfer-Service: String should match pattern"
        ):
            _settings(service_tokens=_services(**{"Transfer-Service": ONE}))

    def test_everything_wrong_is_reported_at_once(self) -> None:
        """An operator fixes the configuration in one go, not one restart per mistake."""
        written = _services(
            **{
                "svc-one": {**ONE, "scopes": []},
                "svc-two": {**ONE, "scopes": ["nope"]},
                "Third": ONE,
            }
        )

        with pytest.raises(ValidationError) as refused:
            _settings(service_tokens=written)

        report = str(refused.value)
        assert "service svc-one.scopes: a service holds at least one scope" in report
        assert "service svc-two.scopes.0: Input should be" in report
        assert "service Third: String should match pattern" in report


def test_rejects_debug_in_production() -> None:
    with pytest.raises(ValidationError, match="debug=True is rejected"):
        _settings(
            service_tokens=_services(**{"svc-one": ONE}), environment="production", debug=True
        )


def test_a_secret_never_shows_in_a_repr_a_dump_or_an_error() -> None:
    settings = _settings(service_tokens=_services(**{"svc-one": ONE}))

    assert isinstance(settings.services["svc-one"].token, SecretStr)
    assert LONG not in repr(settings)
    assert LONG not in str(settings.model_dump())


@pytest.mark.parametrize(
    "changes",
    [
        {},  # a rule of the settings themselves
        {"environment": "production", "debug": True},
        {"ledger_db_port": "not-a-port"},
    ],
    ids=["a service's scope", "debug in production", "another setting"],
)
def test_no_failure_prints_a_secret_even_in_the_whole_traceback(changes) -> None:
    """What an operator reads when the service refuses to start: the full
    traceback, chained exceptions included. Two services are wrong at once,
    so the first token sits on the same line as the second's mistake."""
    two = {"svc-one": ONE, "svc-two": {**LENDING, "scopes": ["nope"]}}
    refused = None
    try:
        _settings(service_tokens=_services(**two), **changes)
    except ValidationError as error:
        refused = error

    assert refused is not None
    if not changes:
        # The error that carries the values is not chained to the one an
        # operator reads: nothing of it can reach the traceback.
        assert refused.__cause__ is None and refused.__context__ is None
    printed = "".join(traceback.format_exception(refused))
    for secret in (LONG, LENDING["token"]):
        assert secret not in printed
        assert secret[:12] not in printed


class TestWhereTheSpansAreSent:
    """``OTEL_EXPORTER_OTLP_ENDPOINT``: an address over HTTP, and nothing else in it."""

    @pytest.mark.parametrize(
        "written", ["http://127.0.0.1:4318", "https://collector.example:4318/", "  http://host "]
    )
    def test_an_address_over_http_is_taken_as_written(self, written: str) -> None:
        settings = _settings(
            service_tokens=_services(**{"svc-one": ONE}), otel_exporter_otlp_endpoint=written
        )

        assert settings.otel_exporter_otlp_endpoint == written.strip()

    @pytest.mark.parametrize(
        "written",
        [
            "127.0.0.1:4318",
            "collector:4318",
            "ftp://127.0.0.1:4318",
            "http://",
            "http://a-user:a-secret@127.0.0.1:4318",
            "http://127.0.0.1:4318?token=a-secret",
            "http://127.0.0.1:4318#a-secret",
            "http://[broken",
        ],
    )
    def test_anything_else_is_refused_and_what_was_given_is_not_repeated(self, written: str) -> None:
        with pytest.raises(ValidationError, match="OTEL_EXPORTER_OTLP_ENDPOINT is a base URL") as refused:
            _settings(service_tokens=_services(**{"svc-one": ONE}), otel_exporter_otlp_endpoint=written)

        assert "a-secret" not in str(refused.value)

    @pytest.mark.parametrize("written", [None, "", "   "])
    def test_nothing_or_empty_is_as_unset(self, written: str | None) -> None:
        settings = _settings(
            service_tokens=_services(**{"svc-one": ONE}), otel_exporter_otlp_endpoint=written
        )

        assert settings.otel_exporter_otlp_endpoint is None

    @pytest.mark.parametrize(
        ("written", "read"), [("http://127.0.0.1:4318", "http://127.0.0.1:4318"), ("", None)]
    )
    def test_it_is_read_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch, written: str, read: str | None
    ) -> None:
        # An empty variable — what `.env.example` carries — is as unset. Built
        # without any file and with what the settings require given here, so
        # that it holds whatever the environment of a run names.
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", written)
        settings = _settings(service_tokens=_services(**{"svc-one": ONE}))

        assert settings.otel_exporter_otlp_endpoint == read


class TestTheExampleEnvFile:
    """What a new developer copies to ``.env``: the whole truth about the settings."""

    def test_it_names_settings_that_exist_and_leaves_out_none_a_start_needs(self) -> None:
        written = {name.upper() for name in dotenv_values(EXAMPLE)}
        fields = Settings.model_fields
        needed = {name.upper() for name, field in fields.items() if field.is_required()}

        assert written <= {
            name.upper() for name in fields
        }  # nothing left over from a renamed setting
        assert needed <= written  # a copy of it has every setting the service insists on

    def test_its_values_are_accepted_as_written_except_the_placeholders(self) -> None:
        example = dotenv_values(EXAMPLE)
        services = json.loads(example["SERVICE_TOKENS"])

        assert services and all(
            set(credential) == {"token", "scopes"} for credential in services.values()
        )
        # The placeholders are what keeps a copied file from running anywhere.
        with pytest.raises(ValidationError, match=NOT_A_TOKEN):
            _settings(**{name.lower(): value for name, value in example.items()})


def test_pydantic_itself_repeats_nothing_of_what_was_given() -> None:
    """Left to itself, the validation error repeats the start of what it was
    given — and with a service of a short name that start ran into its
    secret. The settings keep every value out of their errors."""
    secret = "q" * PRODUCTION_SERVICE_TOKEN_MIN_LENGTH
    wrong = _services(
        **{
            "x": {"token": secret, "scopes": ["nope"]},
            "transfer-service": {"token": "r" * PRODUCTION_SERVICE_TOKEN_MIN_LENGTH, "scopes": []},
        }
    )

    with pytest.raises(ValidationError) as refused:
        _settings(service_tokens=wrong)

    report = str(refused.value)
    assert "service x.scopes.0: Input should be" in report
    assert "service transfer-service.scopes: a service holds at least one scope" in report
    assert "input_value" not in report
    for name in ("x", "transfer-service"):
        assert f'"{name}"' not in report  # not even where the services begin
