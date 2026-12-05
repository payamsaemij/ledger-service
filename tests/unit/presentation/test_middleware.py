"""How a request is named in the log: by its route as declared, or by its path when it took none."""

from starlette.requests import Request

from app.presentation.middleware import route_of


def a_request(path: str, route: object | None = None) -> Request:
    scope = {
        "type": "http",
        "scheme": "http",
        "method": "GET",
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "server": ("ledger-service.test", 80),
        "client": ("caller", 12345),
    }
    if route is not None:
        scope["route"] = route
    return Request(scope)


class Declared:
    path = "/accounts/{account_reference}"


def test_a_request_is_named_by_its_route_with_the_prefix_of_its_routers() -> None:
    request = a_request("/api/v1/accounts/9900000000001234", Declared())
    assert route_of(request) == "/api/v1/accounts/{account_reference}"


def test_a_request_that_matched_no_route_keeps_its_path() -> None:
    assert route_of(a_request("/nowhere/at/all")) == "/nowhere/at/all"
