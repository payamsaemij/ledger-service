"""Command handlers — write-side use cases: posting the bank's operations as
other services ask for them (``post_operation``) or as plain journal entries
(``post_journal``), the two corrections of a posted entry (a reversal and an
adjustment), and the three things a caller can do to a hold (place, capture,
release)."""
