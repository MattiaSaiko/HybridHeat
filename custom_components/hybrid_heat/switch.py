"""Switches of Hybrid Heat: main switch, boolean settings, comfort periods."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HybridHeatConfigEntry
from .coordinator import HybridHeatCoordinator
from .entity import BandEntity, HybridHeatEntity, band_slots, internal_zones
from .inputs import ZoneConfig

PARALLEL_UPDATES = 0

# Boolean Tunables exposed as configuration switches; the key is the field.
#   solar_never_boiler: disable the boiler deficit override while solar
#     thermal is active.
#   battery_surplus_enabled: count battery charging as photovoltaic surplus.
TUNABLE_SWITCHES = ("solar_never_boiler", "battery_surplus_enabled")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HybridHeatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the house switches and the period switches of the zones."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            EnabledSwitch(coordinator),
            *(TunableSwitch(coordinator, key) for key in TUNABLE_SWITCHES),
        ]
    )
    for zone in internal_zones(coordinator.zones):
        async_add_entities(
            (
                BandSwitch(coordinator, zone, profile, number)
                for profile, number in band_slots()
            ),
            config_subentry_id=zone.zone_id,
        )


class EnabledSwitch(HybridHeatEntity, SwitchEntity):
    """Main switch: off switches the devices off once, then commands nothing."""

    def __init__(self, coordinator: HybridHeatCoordinator) -> None:
        super().__init__(coordinator, "enabled")

    @property
    def is_on(self) -> bool:
        return self.coordinator.settings.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_enabled(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_enabled(False)
        self.async_write_ha_state()


class TunableSwitch(HybridHeatEntity, SwitchEntity):
    """A boolean setting of the whole house."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: HybridHeatCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._key = key

    @property
    def is_on(self) -> bool:
        return getattr(self.coordinator.settings.tunables, self._key)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_tunable(self._key, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_tunable(self._key, False)
        self.async_write_ha_state()


class BandSwitch(BandEntity, SwitchEntity):
    """Whether a comfort period counts; off keeps its times."""

    def __init__(
        self,
        coordinator: HybridHeatCoordinator,
        zone: ZoneConfig,
        profile: str,
        number: int,
    ) -> None:
        super().__init__(coordinator, zone, profile, number, "enabled")
        self._attr_translation_key = f"{profile}_band"

    @property
    def is_on(self) -> bool:
        return self.band.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_set_band(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_set_band(enabled=False)
