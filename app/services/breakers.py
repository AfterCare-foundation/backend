# app/services/breakers.py
#
# Global circuit breakers for v2: a fixed-clock-hour cap on new slots and on
# accepted notifies, so a flood cannot run up push costs or fill the database.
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

    def try_acquire(self) -> int | None:
        """Reserve one unit and return the hour, or None at the limit.

        No await in here, so on one event loop a burst cannot pass the limit.
        """
        hour = self._roll()
        if self.count < getattr(settings, self.limit_setting):
            self.count += 1
            return hour
        return None

    def release(self, hour: int) -> None:
        """Give a unit back (the work did not succeed), if the hour is still the same."""
        if hour == self._roll() and self.count > 0:
            self.count -= 1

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


def reset_all() -> None:
    for breaker in (new_slots, notifies):
        breaker.hour = -1
        breaker.count = 0
        breaker.trip_logged = False
