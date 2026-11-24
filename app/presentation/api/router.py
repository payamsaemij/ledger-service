"""The ledger's HTTP API, assembled in one place.

Every router lives under the version prefix ``/api/v1`` (the platform's
convention for Customer and Identity); the health probes are additionally
exposed at the root, where the container health check finds them.
"""

from fastapi import APIRouter

from app.presentation.api.v1 import accounts, health, operations, reservations

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health.router)
api_router.include_router(accounts.router)
api_router.include_router(reservations.router)
api_router.include_router(operations.router)
