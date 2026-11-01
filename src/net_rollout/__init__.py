"""Roll a network change across many devices safely.

Pre-flight checks, idempotency, bounded concurrency, a circuit breaker,
per-device rollback, crash-safe state and a JSON audit trail.
"""

__version__ = "0.1.0"
