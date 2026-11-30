"""Token buckets for the 3D endpoint and the text channel (time is passed in)."""
from __future__ import annotations

from typing import Optional


class TokenBucket:
    """``rate`` tokens a second, at most ``burst`` held; starts full."""

    __slots__ = ("rate", "burst", "tokens", "last")

    def __init__(self, rate: float, burst: float) -> None:
        self.rate = float(rate)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.last: Optional[float] = None

    def has(self, now: float, n: float = 1.0) -> bool:
        """Refill to ``now`` and say whether ``n`` tokens are there, spending none."""
        if self.last is None:
            self.last = now
        elif now > self.last:
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
            self.last = now
        return self.tokens >= n

    def spend(self, n: float) -> None:
        """Take ``n`` tokens (after ``has`` said yes)."""
        self.tokens = max(0.0, self.tokens - n)

    def take(self, now: float, n: float = 1.0) -> bool:
        """Spend ``n`` tokens if there are that many; a clock going backwards adds none."""
        if self.has(now, n):
            self.tokens -= n
            return True
        return False
