"""The events that cross the ledger's boundary, as use cases.

- ``envelope``: the wire format every event on the platform's topics shares.
- ``account_events``: the consumer side — the ledger follows Account Service.
- ``ledger_events``: what the ledger announces about its accounts.
- ``outbox_publisher``: the background pass that publishes the outbox.
- ``ports``: the ports these use cases depend on — the outbox, the inbox and
  the events waiting for their account.
"""
