"""Timing memory: climate minimum times and confirmation of a changing signal."""

from __future__ import annotations

from datetime import datetime, timedelta

from .models import Tunables


class ClimateGuard:
    """Keep the climates of a zone on, or off, for a minimum time.

    The minimum times count from the last switch; with no recorded switch a
    change is immediate.
    """

    def __init__(self) -> None:
        self._on: dict[str, bool] = {}
        self._switched: dict[str, datetime] = {}
        # Zones whose wanted state is being held back.
        self._pending: set[str] = set()

    def seed(self, zone_id: str, on: bool) -> None:
        """Set the real state of the climates, without a switch time."""
        self._on[zone_id] = on
        self._switched.pop(zone_id, None)
        self._pending.discard(zone_id)

    def release(self, zone_id: str) -> None:
        """Drop the last switch time: the next change is immediate."""
        self._switched.pop(zone_id, None)

    def forget(self, zone_id: str) -> None:
        """Drop everything remembered about a zone."""
        self._on.pop(zone_id, None)
        self.release(zone_id)
        self._pending.discard(zone_id)

    def is_on(self, zone_id: str) -> bool:
        return self._on.get(zone_id, False)

    def decide(
        self,
        zone_id: str,
        wanted: bool,
        now: datetime,
        tun: Tunables,
        *,
        forced: bool = False,
    ) -> bool:
        """Return the state to command; `forced` ignores the minimum times."""
        on = self.is_on(zone_id)
        if wanted != on:
            allowed = self._allowed_at(zone_id, now, tun)
            if not forced and allowed is not None and now < allowed:
                self._pending.add(zone_id)
                return on
            self._switched[zone_id] = now
        self._pending.discard(zone_id)
        self._on[zone_id] = wanted
        return wanted

    def _allowed_at(
        self, zone_id: str, now: datetime, tun: Tunables
    ) -> datetime | None:
        """Return when the zone may switch again, None if it never switched."""
        switched = self._switched.get(zone_id)
        if switched is None:
            return None
        if switched > now:
            # The clock went backwards.
            switched = self._switched[zone_id] = now
        min_s = tun.climate_min_on_s if self.is_on(zone_id) else tun.climate_min_off_s
        return switched + timedelta(seconds=min_s)

    def next_transition_at(self, now: datetime, tun: Tunables) -> datetime | None:
        """Return the earliest future time at which a held switch is allowed."""
        due = [
            allowed
            for zone_id in self._pending
            if (allowed := self._allowed_at(zone_id, now, tun)) is not None
            and allowed > now
        ]
        return min(due, default=None)


class Confirm:
    """Follow a boolean signal only once it has held for a delay."""

    def __init__(self) -> None:
        self._value: dict[str, bool] = {}
        # Keys whose signal differs -> (since when, delay).
        self._changing: dict[str, tuple[datetime, timedelta]] = {}

    def update(self, key: str, raw: bool, now: datetime, delay_s: float) -> bool:
        """Return the confirmed value; the first one for a key is adopted."""
        value = self._value.setdefault(key, raw)
        if raw == value:
            self._changing.pop(key, None)
            return value
        since, _ = self._changing.get(key, (now, None))
        since = min(since, now)  # The clock may have gone backwards.
        delay = timedelta(seconds=delay_s)
        if now - since >= delay:
            self._changing.pop(key, None)
            self._value[key] = raw
            return raw
        self._changing[key] = (since, delay)
        return value

    def forget(self, key: str) -> None:
        self._value.pop(key, None)
        self._changing.pop(key, None)

    def next_transition_at(self, now: datetime) -> datetime | None:
        """Return the earliest future time at which a change is confirmed."""
        due = [
            when
            for since, delay in self._changing.values()
            if (when := min(since, now) + delay) > now
        ]
        return min(due, default=None)
