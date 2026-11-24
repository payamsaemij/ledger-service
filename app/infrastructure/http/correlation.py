"""Request-id correlation (the platform's CONTRACT-D D1 seam).

The middleware in ``app.presentation.middleware`` echoes-or-mints an ``X-Request-ID`` per
request and stores it in the contextvar below; future outbound HTTP
adapters read it here and forward the header, so a trace can span
services. Infrastructure-only on purpose — the domain never sees it.
"""

from contextvars import ContextVar

#: Header every outbound call forwards when a request id is in scope.
REQUEST_ID_HEADER = "X-Request-ID"

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)


def current_request_id() -> str | None:
    """The ambient request id, or None outside a request."""
    return request_id_var.get()
