"""Maintenance use cases: run by the service itself or by an operator, never by
an API request — opening the ledger's own accounts at start-up, the expiry
sweep and the rebuild of the balance projections."""
