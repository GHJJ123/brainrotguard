"""Server-side watch clock.

The player page checks in with its state (playing or not). The meter credits
the wall-clock time between consecutive check-ins of one (profile, video)
while the previous check-in said it was playing. It does no I/O and has no
clock of its own: the caller passes ``now``, so it can be tested with explicit
times.

No lock: the only caller is an ``async def`` route running on the event loop.
"""

from dataclasses import dataclass
from typing import Optional

# Most time credited for one gap between check-ins (seconds). Sits just above
# the page's 25-second watchdog so time watched during a blackout is credited
# when the connection returns.
MAX_CREDIT_GAP = 30.0

# A previous check-in older than this is ignored, and entries this old are
# swept away (seconds).
STALE_AFTER = 120.0


@dataclass
class _Entry:
    last_seen: float
    playing: bool
    carry: float  # fractional seconds not yet returned


class WatchMeter:
    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], _Entry] = {}
        self._last_sweep: Optional[float] = None

    def __len__(self) -> int:
        return len(self._entries)

    def check_in(self, profile_id: str, video_id: str, playing: bool, now: float) -> int:
        """Record a check-in; return whole seconds to add to the watch log."""
        key = (profile_id, video_id)
        prev = self._entries.get(key)

        if prev is None or now - prev.last_seen > STALE_AFTER:
            carry = 0.0
        else:
            carry = prev.carry
            if prev.playing:
                carry += min(max(now - prev.last_seen, 0.0), MAX_CREDIT_GAP)

        credit = int(carry)
        self._entries[key] = _Entry(last_seen=now, playing=playing, carry=carry - credit)
        self._sweep(now)
        return credit

    def _sweep(self, now: float) -> None:
        """At most once every STALE_AFTER seconds, drop entries older than that."""
        if self._last_sweep is None:
            self._last_sweep = now
            return
        if now - self._last_sweep <= STALE_AFTER:
            return
        stale = [k for k, e in self._entries.items() if now - e.last_seen > STALE_AFTER]
        for k in stale:
            del self._entries[k]
        self._last_sweep = now
