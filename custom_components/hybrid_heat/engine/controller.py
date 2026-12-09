"""Engine controller: composes the pure engine modules into one evaluation."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .actuator import (
    ActuatorChoice,
    SourceState,
    ZoneCommands,
    choose_actuator,
    hold_climate,
    plan_commands,
    pv_enough,
)
from .boiler import (
    BoilerController,
    DeficitTracker,
    valves_need_heat,
    zone_calls_boiler,
)
from .models import (
    Actuator,
    HouseInputs,
    Mode,
    Phase,
    Tunables,
    ZoneInputs,
    ZoneSettings,
)
from .phase import resolve_phase
from .sources import active_source, pv_surplus_w, update_solar_active
from .target import resolve_target
from .timing import ClimateGuard, Confirm

# How much later the next comfort start may move before a preheat that has
# started is dropped (the schedule changed).
_PREHEAT_LATCH_TOLERANCE_MIN = 5.0
# Phases that switch the climates without waiting for the minimum times.
_FORCED_PHASES = frozenset({Phase.OFF, Phase.ANTIFREEZE, Phase.WINDOW_OPEN})


@dataclass(frozen=True)
class ZoneResult:
    """Everything decided for one zone in one evaluation."""

    target_c: float
    phase: Phase
    reason: str
    actuator: Actuator
    actuator_reason: str
    commands: ZoneCommands
    heat_request: bool
    # The zone's antifreeze setpoint: a valve switched off is left alone there.
    antifreeze_c: float | None = None
    temperature_c: float | None = None
    is_comfort: bool = False


@dataclass(frozen=True)
class EngineResult:
    """Everything decided for the house in one evaluation."""

    zones: dict[str, ZoneResult]
    boiler_on: bool | None
    active_source: str
    next_boiler_transition: datetime | None
    # When a held climate switch, a surplus being confirmed or a closed
    # window's delay is due.
    next_zone_transition: datetime | None = None


class HybridHeatEngine:
    """Stateful engine: keeps the memory needed for hysteresis between cycles."""

    def __init__(
        self, tun: Tunables = Tunables(), boiler_initial_on: bool = False
    ) -> None:
        self._tun = tun
        self._boiler = BoilerController(tun, initial_on=boiler_initial_on)
        self._deficits = DeficitTracker(tun)
        self._solar_active = False
        self._phases: dict[str, Phase] = {}
        self._actuators: dict[str, Actuator] = {}
        self._guard = ClimateGuard()
        self._surplus = Confirm()
        # Zones whose climate state has been read from the device.
        self._seeded: set[str] = set()
        self._settings: dict[str, ZoneSettings] = {}
        # Zones whose window counted open -> closed since, None while open.
        self._windows: dict[str, datetime | None] = {}
        # Zones whose preheat has started -> minutes to comfort last cycle.
        self._preheat_latch: dict[str, float] = {}
        # Zones whose climate the user switched on by hand outside the
        # schedule: it is left alone until the zone leaves that situation.
        self._manual: set[str] = set()
        # The last reading of `climate_is_on` of each zone.
        self._climate_seen: dict[str, bool] = {}

    def set_tunables(self, tun: Tunables) -> None:
        """Use new tunables from the next evaluation on, keeping all memory."""
        self._tun = tun
        self._boiler.set_tunables(tun)
        self._deficits.set_tunables(tun)

    def seed_boiler(self, is_on: bool) -> None:
        """Set the boiler relay's real state, once it is known."""
        self._boiler.seed(is_on)

    def release_zone(self, zone_id: str) -> None:
        """Let the next climate switch of a zone ignore the minimum times."""
        self._guard.release(zone_id)

    def evaluate(
        self, house: HouseInputs, zones: list[ZoneInputs], now: datetime
    ) -> EngineResult:
        """Evaluate the whole house and return the commands to apply."""
        tun = self._tun
        self._forget_removed(zones)
        if not house.enabled:
            return self._evaluate_disabled(house, zones)

        # A climate in the user's hands draws power the engine does not
        # control: it is not photovoltaic surplus put to use.
        pv = pv_surplus_w(
            house.grid_export_w,
            sum(z.climate_power_w for z in zones if z.zone_id not in self._manual),
        )
        self._solar_active = update_solar_active(
            self._solar_active, house.solar_c, tun
        )
        src = SourceState(house.outdoor_c, self._solar_active, house.solar_c, pv)

        results: dict[str, ZoneResult] = {}
        boiler_demand = False
        solar_effective_any = False
        pv_used_any = False

        for zone in zones:
            zid = zone.zone_id
            seeded_now = self._seed_climate(zone)
            if self._settings.get(zid, zone.settings) != zone.settings:
                # A change made by the user acts at once.
                self._guard.release(zid)
            self._settings[zid] = zone.settings
            target = resolve_target(
                zone,
                house,
                tun,
                preheat_latched=self._preheat_latched(zone),
                window_held=self._window_held(zone, now),
            )
            if target.reason == "preheat":
                assert zone.minutes_to_next_comfort is not None
                self._preheat_latch[zid] = zone.minutes_to_next_comfort
            else:
                self._preheat_latch.pop(zid, None)
            manual = self._update_manual(zone, target.reason, seeded_now)
            phase = resolve_phase(target, zone, self._phases.get(zid), tun)
            prev = self._actuators.get(zid)
            pv_available = self._surplus.update(
                zid, pv_enough(pv, prev, tun), now, tun.pv_confirm_s
            )
            choice = choose_actuator(zone, phase, src, prev, tun, pv_available)
            planned = plan_commands(
                zone,
                target.target_c,
                choice,
                self._guard.is_on(zid),
                tun,
                preheating=phase == Phase.PREHEATING,
            )
            if manual and seeded_now and planned.climate_on:
                # Found running at start, and the engine would run it itself
                # (surplus, cold climate-only zone): it is the engine's.
                self._manual.discard(zid)
                manual = False
            if manual:
                commands = replace(
                    planned,
                    climate_on=False,
                    climate_setpoint_c=None,
                    climate_free=True,
                )
                actuator_reason = "manual_climate"
            else:
                commands, actuator_reason = self._guard_climate(
                    zid, phase, target.target_c, choice, planned, now
                )
            self._phases[zid] = phase
            self._actuators[zid] = choice.actuator

            # A climate switched on heats, also as frost protection of a
            # zone without valves.
            heat_request = (
                not commands.devices_off
                and (valves_need_heat(zone, commands, tun) or commands.climate_on)
            )
            results[zid] = ZoneResult(
                target_c=target.target_c,
                phase=phase,
                reason=target.reason,
                actuator=choice.actuator,
                actuator_reason=actuator_reason,
                commands=commands,
                heat_request=heat_request,
                antifreeze_c=zone.settings.antifreeze_c,
                temperature_c=zone.temperature_c,
                is_comfort=target.is_comfort,
            )

            deficit_active = self._update_deficit(
                zone, target.target_c, choice, now
            )
            if not commands.devices_off and zone_calls_boiler(
                zone, choice, commands, deficit_active, tun
            ):
                boiler_demand = True
            solar_effective_any |= choice.reason == "solar_thermal"
            pv_used_any |= choice.reason == "pv_surplus"

        boiler_on: bool | None = None
        next_transition: datetime | None = None
        if house.boiler_configured:
            boiler_on = self._boiler.decide(boiler_demand, now)
            next_transition = self._boiler.next_transition_at(now)

        return EngineResult(
            zones=results,
            boiler_on=boiler_on,
            active_source=active_source(solar_effective_any, pv_used_any),
            next_boiler_transition=next_transition,
            next_zone_transition=self._next_zone_transition(now),
        )

    def _window_held(self, zone: ZoneInputs, now: datetime) -> bool:
        """Return whether a window that counted open still counts.

        It does while open and, once closed, for the closing delay. An
        opening shorter than the opening delay never counted.
        """
        zid = zone.zone_id
        if zone.window_open_s is not None:
            # Reopened during the closing delay, or open long enough.
            if zid in self._windows or zone.window_open_s > self._tun.window_delay_s:
                self._windows[zid] = None
            return zid in self._windows
        if zid not in self._windows:
            return False
        closed = self._windows[zid]
        # `min`: the clock may have gone backwards.
        closed = now if closed is None else min(closed, now)
        if now - closed >= timedelta(seconds=self._tun.window_close_delay_s):
            del self._windows[zid]
            return False
        self._windows[zid] = closed
        return True

    def _next_zone_transition(self, now: datetime) -> datetime | None:
        """Return the earliest future time at which a zone may change."""
        delay = timedelta(seconds=self._tun.window_close_delay_s)
        due = [
            self._guard.next_transition_at(now, self._tun),
            self._surplus.next_transition_at(now),
            *(closed + delay for closed in self._windows.values() if closed),
        ]
        return min((when for when in due if when and when > now), default=None)

    def _seed_climate(self, zone: ZoneInputs) -> bool:
        """Adopt the climates' real state, once they can be read.

        A climate found running is taken as one this engine switched on, so
        that the hysteresis keeps it on. Return whether it seeded now.
        """
        zid = zone.zone_id
        if zid in self._seeded or not zone.climate_available:
            return False
        self._seeded.add(zid)
        self._adopt_running(zid, zone.climate_is_on)
        return True

    def _adopt_running(self, zid: str, on: bool) -> None:
        """Take the real state of the climates as the engine's own."""
        self._guard.seed(zid, on)
        if on:
            self._phases[zid] = Phase.PREHEATING
            self._actuators[zid] = Actuator.CLIMATE

    def _update_manual(
        self, zone: ZoneInputs, reason: str, seeded_now: bool
    ) -> bool:
        """Return whether the zone's climate is in the user's hands.

        Outside the schedule (Auto, `default_eco`) a climate that turns on
        while the engine holds it off was switched on by hand; so is one
        found running when the engine starts. It is then left alone until
        the zone leaves that situation, when the engine adopts what it finds.
        A rising edge is needed: a climate still reading `heat` after the
        engine switched it off is not the user's.
        """
        zid = zone.zone_id
        on = zone.climate_is_on
        seen = self._climate_seen.get(zid)
        self._climate_seen[zid] = on
        eligible = (
            zone.settings.mode is Mode.AUTO
            and reason == "default_eco"
            and zone.has_climate
            and zone.climate_available
        )
        if eligible and on:
            if zid in self._manual:
                return True
            if seeded_now or (seen is False and not self._guard.is_on(zid)):
                self._manual.add(zid)
                return True
            return False
        if zid in self._manual:
            self._manual.discard(zid)
            self._adopt_running(zid, on)
        return False

    def _guard_climate(
        self,
        zid: str,
        phase: Phase,
        target_c: float,
        choice: ActuatorChoice,
        planned: ZoneCommands,
        now: datetime,
    ) -> tuple[ZoneCommands, str]:
        """Apply the minimum times; return the commands and their reason."""
        seeded = zid in self._seeded
        on = self._guard.decide(
            zid,
            planned.climate_on,
            now,
            self._tun,
            forced=not seeded or phase in _FORCED_PHASES,
        )
        if not seeded:
            # The real state is unknown: no switch to count from.
            self._guard.release(zid)
        if on == planned.climate_on:
            return planned, choice.reason
        reason = "climate_min_on" if on else "climate_min_off"
        return hold_climate(planned, on, target_c), reason

    def _evaluate_disabled(
        self, house: HouseInputs, zones: list[ZoneInputs]
    ) -> EngineResult:
        """Return the result of a disabled house: it commands nothing.

        Disabled means hands off: no valve, climate or boiler command, not
        even frost protection. The zones still report their state, and the
        engine forgets what it remembered so that enabling it again starts
        from a clean state.
        """
        results: dict[str, ZoneResult] = {}
        for zone in zones:
            zid = zone.zone_id
            target = resolve_target(zone, house, self._tun)
            self._forget(zid)
            self._phases[zid] = Phase.OFF
            results[zid] = ZoneResult(
                target_c=target.target_c,
                phase=Phase.OFF,
                reason=target.reason,
                actuator=Actuator.NONE,
                actuator_reason="zone_off",
                commands=ZoneCommands(None, False, None),
                heat_request=False,
                antifreeze_c=zone.settings.antifreeze_c,
                temperature_c=zone.temperature_c,
                is_comfort=target.is_comfort,
            )
        self._solar_active = update_solar_active(
            self._solar_active, house.solar_c, self._tun
        )
        return EngineResult(
            zones=results,
            boiler_on=False if house.boiler_configured else None,
            active_source=active_source(False, False),
            next_boiler_transition=None,
        )

    def _preheat_latched(self, zone: ZoneInputs) -> bool:
        """Return whether a started preheat still holds for this cycle.

        It holds while the next comfort start stays where it was: a jump
        later by more than the tolerance means the schedule changed. Every
        other condition (Auto mode, house occupied, window closed, enabled,
        schedule off) is checked by `resolve_target` before the preheat rule.
        """
        previous = self._preheat_latch.get(zone.zone_id)
        minutes = zone.minutes_to_next_comfort
        return (
            previous is not None
            and minutes is not None
            and minutes <= previous + _PREHEAT_LATCH_TOLERANCE_MIN
        )

    def _update_deficit(
        self,
        zone: ZoneInputs,
        target_c: float,
        choice: ActuatorChoice,
        now: datetime,
    ) -> bool:
        """Track the deficit of a zone while solar serves it; return if active."""
        if zone.temperature_c is None or choice.reason != "solar_thermal":
            self._deficits.forget(zone.zone_id)
            return False
        return self._deficits.update(zone.zone_id, target_c - zone.temperature_c, now)

    def _forget_removed(self, zones: list[ZoneInputs]) -> None:
        """Drop the memory of zones that no longer appear in the input."""
        current = {z.zone_id for z in zones}
        for zid in set(self._phases) - current:
            self._forget(zid)

    def _forget(self, zid: str) -> None:
        """Drop everything remembered about a zone."""
        self._phases.pop(zid, None)
        self._actuators.pop(zid, None)
        self._preheat_latch.pop(zid, None)
        self._deficits.forget(zid)
        self._guard.forget(zid)
        self._surplus.forget(zid)
        self._seeded.discard(zid)
        self._manual.discard(zid)
        self._climate_seen.pop(zid, None)
        self._settings.pop(zid, None)
        self._windows.pop(zid, None)
