"""Times of Hybrid Heat: start and end of the comfort periods."""

from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HybridHeatConfigEntry
from .coordinator import HybridHeatCoordinator
from .entity import BandEntity, band_slots, internal_zones
from .inputs import ZoneConfig

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HybridHeatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the period times of every zone with the internal schedule."""
    coordinator = entry.runtime_data
    for zone in internal_zones(coordinator.zones):
        async_add_entities(
            (
                BandTime(coordinator, zone, profile, number, edge)
                for profile, number in band_slots()
                for edge in ("start", "end")
            ),
            config_subentry_id=zone.zone_id,
        )


class BandTime(BandEntity, TimeEntity):
    """Start or end of one comfort period; unknown while never set."""

    def __init__(
        self,
        coordinator: HybridHeatCoordinator,
        zone: ZoneConfig,
        profile: str,
        number: int,
        edge: str,
    ) -> None:
        super().__init__(coordinator, zone, profile, number, edge)
        self._attr_translation_key = f"{profile}_{edge}"
        self._edge = edge

    @property
    def native_value(self) -> time | None:
        return getattr(self.band, self._edge)

    async def async_set_value(self, value: time) -> None:
        # Python callers may pass a time zone (every evaluation would fail on
        # it) or microseconds (not read back from the Store).
        await self.async_set_band(
            **{self._edge: value.replace(tzinfo=None, microsecond=0)}
        )
