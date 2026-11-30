"""Base entity and devices of Hybrid Heat.

One device for the house, one per zone (attached to its config subentry,
`via_device` the house). Entities read the coordinator: user settings from
`coordinator.settings`, decisions from `coordinator.data`. They never write a
setting on their own: the coordinator's Store is the single source of truth.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, PROFILES, SCHEDULE_INTERNAL
from .coordinator import HybridHeatCoordinator
from .engine.controller import ZoneResult
from .engine.schedule import MAX_BANDS
from .inputs import BandSettings, ZoneConfig

HOUSE = "house"
# Platform and unique id suffix of the entities of one comfort period.
_BAND_ENTITIES = (
    (Platform.TIME, "start"),
    (Platform.TIME, "end"),
    (Platform.SWITCH, "enabled"),
)


def _identifier(entry: ConfigEntry, scope: str) -> tuple[str, str]:
    return (DOMAIN, f"{entry.entry_id}_{scope}")


def house_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Return the device of the house-wide entities."""
    return DeviceInfo(
        identifiers={_identifier(entry, HOUSE)},
        name=entry.title,
        entry_type=DeviceEntryType.SERVICE,
    )


def zone_device_info(entry: ConfigEntry, zone: ZoneConfig) -> DeviceInfo:
    """Return the device of a zone, linked to the house device."""
    return DeviceInfo(
        identifiers={_identifier(entry, zone.zone_id)},
        name=zone.name,
        entry_type=DeviceEntryType.SERVICE,
        via_device=_identifier(entry, HOUSE),
    )


@callback
def async_register_house_device(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Create the house device before the platforms add the zone devices.

    The platforms are set up concurrently, so a zone device could otherwise
    reference a `via_device` that does not exist yet.
    """
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **house_device_info(entry)
    )


def internal_zones(zones: Iterable[ZoneConfig]) -> list[ZoneConfig]:
    """Return the zones whose comfort periods are edited from entities."""
    return [z for z in zones if z.schedule_source == SCHEDULE_INTERNAL]


def band_slots() -> Iterator[tuple[str, int]]:
    """Yield profile and number (from 1) of every comfort period."""
    for profile in PROFILES:
        for number in range(1, MAX_BANDS + 1):
            yield profile, number


def _band_key(profile: str, number: int, suffix: str) -> str:
    return f"{profile}_{number}_{suffix}"


@callback
def async_remove_band_entities(
    hass: HomeAssistant, entry: ConfigEntry, zones: Iterable[ZoneConfig]
) -> None:
    """Remove the period entities of the zones without the internal schedule.

    The periods themselves stay in the Store, so they come back unchanged.
    """
    registry = er.async_get(hass)
    for zone in zones:
        if zone.schedule_source == SCHEDULE_INTERNAL:
            continue
        for profile, number in band_slots():
            for platform, suffix in _BAND_ENTITIES:
                key = _band_key(profile, number, suffix)
                unique_id = f"{entry.entry_id}_{zone.zone_id}_{key}"
                if entity_id := registry.async_get_entity_id(
                    platform, DOMAIN, unique_id
                ):
                    registry.async_remove(entity_id)


class HybridHeatEntity(CoordinatorEntity[HybridHeatCoordinator]):
    """An entity of the house (`zone` None) or of one zone."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HybridHeatCoordinator,
        key: str,
        zone: ZoneConfig | None = None,
    ) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._zone_id = zone.zone_id if zone is not None else None
        scope = self._zone_id or HOUSE
        self._attr_unique_id = f"{entry.entry_id}_{scope}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = (
            zone_device_info(entry, zone)
            if zone is not None
            else house_device_info(entry)
        )

    @property
    def available(self) -> bool:
        """Unavailable without data or once the zone is no longer evaluated."""
        data = self.coordinator.data
        if not super().available or data is None:
            return False
        return self._zone_id is None or self._zone_id in data.zones

    @property
    def zone_id(self) -> str:
        """Return the zone id; only valid for zone entities."""
        assert self._zone_id is not None
        return self._zone_id

    @property
    def zone_result(self) -> ZoneResult | None:
        """Return the last decision for the zone, None when missing."""
        data = self.coordinator.data
        if data is None or self._zone_id is None:
            return None
        return data.zones.get(self._zone_id)


class BandEntity(HybridHeatEntity):
    """An entity editing one comfort period of a zone.

    Subclasses set their own translation key: the one of the unique id also
    carries the period number, which here is a translation placeholder.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: HybridHeatCoordinator,
        zone: ZoneConfig,
        profile: str,
        number: int,
        suffix: str,
    ) -> None:
        super().__init__(coordinator, _band_key(profile, number, suffix), zone)
        self._attr_translation_placeholders = {"number": str(number)}
        self._zone = zone
        self._profile = profile
        self._index = number - 1

    @property
    def band(self) -> BandSettings:
        program = self.coordinator.settings.program_for(self._zone)
        return program.band(self._profile, self._index)

    async def async_set_band(self, **changes: Any) -> None:
        await self.coordinator.async_set_band(
            self.zone_id, self._profile, self._index, **changes
        )
        self.async_write_ha_state()
