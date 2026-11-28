"""The ledger's side of Kafka (CONTRACT-C): adapters, and the topics and groups it uses.

Every service of the platform keeps the same reliability shape: a
transactional outbox and inbox, at-least-once delivery, and a process that
never crashes because the broker is down. The Kafka adapters live in
``kafka``; ``runtime`` starts and stops them with the application.
"""

from app.infrastructure.events.kafka import EventConsumerThread, KafkaEventBroker

#: Where Account Service announces its accounts; the ledger consumes it.
ACCOUNT_EVENTS_TOPIC = "account.events.v1"
#: The ledger's consumer group there — one constant name per service, so a
#: restart resumes where the service left off.
ACCOUNT_EVENTS_CONSUMER_GROUP = "ledger-service-account-events"

#: Where the ledger announces its own events (provisioning outcomes).
LEDGER_EVENTS_TOPIC = "ledger.events.v1"

__all__ = [
    "ACCOUNT_EVENTS_CONSUMER_GROUP",
    "ACCOUNT_EVENTS_TOPIC",
    "EventConsumerThread",
    "KafkaEventBroker",
    "LEDGER_EVENTS_TOPIC",
]
