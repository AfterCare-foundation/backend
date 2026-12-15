# app/services/breakers.py
#
# Global circuit breakers: a fixed-clock-hour cap on new devices, inboxes and cards, on
# accepted notifies and on stored messages (with no sender limit on the server,
# the messages cap is its only volume brake), so a flood cannot run up push costs or fill the database.
#
# Process-local and in memory on purpose: nothing is stored. The counters are
# per process. Scalingo runs one web process for now; with N processes the real
# limit is N times the setting.
#
# Logging: one line per trip per hour, with the breaker's name and nothing else.

import logging
import time

from app.config import settings

logger = logging.getLogger(__name__)


class HourlyBreaker:
    def __init__(self, name: str, limit_setting: str, clock=time.time):
        self.name = name
        self.limit_setting = limit_setting
        self.clock = clock
        self.hour = -1
        self.count = 0
        self.trip_logged = False

    def _roll(self) -> int:
        hour = int(self.clock() // 3600)
        if hour != self.hour:
            self.hour = hour
            self.count = 0
            self.trip_logged = False
        return hour

    def try_acquire(self, n: int = 1) -> int | None:
        """Reserve n units and return the hour, or None when they would pass the limit.

        No await in here, so on one event loop a burst cannot pass the limit.
        """
        hour = self._roll()
        if self.count + n <= getattr(settings, self.limit_setting):
            self.count += n
            return hour
        return None

    def release(self, hour: int, n: int = 1) -> None:
        """Give n units back (the work did not succeed), if the hour is still the same."""
        if hour == self._roll():
            self.count = max(0, self.count - n)

    def trip(self) -> bool:
        """True the first time in this hour; that time it also logs."""
        self._roll()
        if self.trip_logged:
            return False
        self.trip_logged = True
        logger.warning("Circuit breaker tripped: %s", self.name)
        return True


new_slots = HourlyBreaker("new_slots", "breaker_new_slots_per_hour")
notifies = HourlyBreaker("notifies", "breaker_notifies_per_hour")
messages = HourlyBreaker("messages", "breaker_messages_per_hour")


def reset_all() -> None:
    for breaker in (new_slots, notifies, messages):
        breaker.hour = -1
        breaker.count = 0
        breaker.trip_logged = False
