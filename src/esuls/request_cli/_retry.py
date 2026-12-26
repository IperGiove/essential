"""Retry timing shared by the clients."""
from __future__ import annotations

import random


def _apply_jitter(delay: float, jitter: float) -> float:
    """Add random jitter to delay to prevent thundering herd."""
    if jitter <= 0:
        return delay
    return delay + random.uniform(0, delay * jitter)
