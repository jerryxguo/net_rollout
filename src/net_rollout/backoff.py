"""Exponential back-off with jitter, for transient errors only."""

import random
from collections.abc import Callable


def backoff_delay(
    attempt: int,
    base: float,
    factor: float = 2.0,
    max_delay: float = 8.0,
    random_fraction: Callable[[], float] = random.random,
) -> float:
    """The wait after a failed attempt: base * factor^(attempt-1), capped, plus up to 25%."""
    delay = min(max_delay, base * factor ** (attempt - 1))
    # Jitter, so 500 devices do not retry in step.
    return delay + random_fraction() * delay * 0.25
