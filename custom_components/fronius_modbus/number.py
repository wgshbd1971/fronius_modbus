import logging

from .const import (
    STORAGE_NUMBER_TYPES,
    ENTITY_PREFIX,
)

from homeassistant.components.number import (
    NumberEntity,
)

from .hub import Hub
from .storage_control import STORAGE_RATES
from .base import FroniusModbusBaseEntity

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(hass, config_entry, async_add_entities) -> None:
    hub:Hub = config_entry.runtime_data

    entities = []

    if hub.pv_control_configured:
        entities.extend(
            [
                FroniusModbusNumber(
                    ENTITY_PREFIX,
                    hub,
                    hub.device_info_inverter,
                    "Solar output limit percentage",
                    "WMaxLimPct",
                    min=0,
                    max=100,
                    unit="%",
                    mode="box",
                    native_step=0.01,
                ),
                FroniusModbusNumber(
                    ENTITY_PREFIX,
                    hub,
                    hub.device_info_inverter,
                    "Solar output limit",
                    "pv_output_limit_w",
                    min=0,
                    max=hub.data["max_power"],
                    unit="W",
                    mode="box",
                    native_step=10,
                ),
            ]
        )
    else:
        _LOGGER.warning(
            "Solar output controls are unavailable because the inverter did not "
            "expose a valid SunSpec immediate-control block"
        )

    if hub.storage_configured:

        for number_info in STORAGE_NUMBER_TYPES:

            max = None
            max_key = number_info[2].get('max_key')
            if not max_key is None:
                max = hub.data.get(max_key)
            if max is None:
                max = number_info[2]['max']

            number = FroniusModbusNumber(
                ENTITY_PREFIX,
                hub,
                hub.device_info_storage,
                number_info[0],
                number_info[1],
                min = number_info[2]['min'],
                max = max,
                unit = number_info[2]['unit'],
                mode = number_info[2]['mode'],
                native_step = number_info[2]['step'],
            )
            entities.append(number)

    async_add_entities(entities)
class FroniusModbusNumber(FroniusModbusBaseEntity, NumberEntity):
    """Representation of a Battery Storage Modbus number."""

    @property
    def native_value(self) -> float | None:
        """Return the current value in watts."""

        return self._hub.data.get(self._key)

    async def async_set_native_value(self, value: float) -> None:
        """Change the selected value."""

        if self._key == 'minimum_reserve':
            await self._hub.set_minimum_reserve(value)
        elif self._key in STORAGE_RATES:
            await self._hub.set_storage_power(self._key, value)
        elif self._key == 'pv_output_limit_w':
            await self._hub.set_pv_output_limit_w(value)
        elif self._key == 'WMaxLimPct':
            await self._hub.set_pv_limit_pct(value)

        #_LOGGER.debug(f"Number {self._key} set to {value}")
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return depending on mode."""
        if self._key == 'minimum_reserve':
            return self._hub.available("soc")
        if self._key in ('pv_output_limit_w', 'WMaxLimPct'):
            return self._hub.available("Conn") and self._hub.pv_control_configured
        return self._hub.available("soc") and self._hub.storage_extended_control_mode in STORAGE_RATES[self._key][0]
