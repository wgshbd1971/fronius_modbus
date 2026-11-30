"""Fronius Modbus Hub."""
from __future__ import annotations

import logging
import asyncio
import time
from functools import wraps
from datetime import timedelta
from typing import Optional
from importlib.metadata import version, PackageNotFoundError
from packaging.version import Version

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.core import HomeAssistant
from aiohttp import ClientError, ClientSession

from .froniusmodbusclient import FroniusModbusClient
from .froniusrestclient import FroniusRestClient, FroniusRestError

from .const import (
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)
REST_REFRESH_INTERVAL_SECONDS = 60

class Hub:
    """Hub for Fronius Battery Storage Modbus Interface"""

    PYMODBUS_VERSION = '3.9.2'

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        host: str,
        port: int,
        inverter_unit_id: int,
        meter_unit_ids,
        scan_interval: int,
        rest_session: ClientSession | None = None,
        rest_username: str | None = None,
        rest_password: str | None = None,
    ) -> None:
        """Init hub."""
        self._hass = hass
        self._name = name

        self._id = f"{name.lower()}_{host.lower().replace('.', '')}"
        self.online = True        

        self._client = FroniusModbusClient(host=host, port=port, inverter_unit_id=inverter_unit_id, meter_unit_ids=meter_unit_ids, timeout=max(3, (scan_interval - 1)))
        self._rest_client = (
            FroniusRestClient(rest_session, host, rest_username, rest_password)
            if rest_session is not None and rest_username and rest_password
            else None
        )
        self._normal_export_limit_w = None
        self._scan_interval = timedelta(seconds=scan_interval)
        self._next_rest_refresh = 0.0
        self._unsub_interval_method = None
        self._entities = []
        self._operation_lock = asyncio.Lock()

    def toggle_busy(func):
        @wraps(func)
        async def wrapper(self, *args, **kwargs):
            # A control command must wait for an in-progress poll instead of
            # being silently discarded. asyncio.Lock also releases safely if
            # the operation raises or is cancelled.
            async with self._operation_lock:
                return await func(self, *args, **kwargs)
        return wrapper

    @toggle_busy
    async def init_data(self):
        await self._hass.async_add_executor_job(self.check_pymodbus_version)  
        await self._client.init_data()

        if self.storage_configured:
            await self._hass.async_add_executor_job(self._client.get_json_storage_info)

        if self._rest_client is not None:
            await self._async_refresh_rest_data(force=True)

    def check_pymodbus_version(self):
        try:
            installed = Version(version("pymodbus"))
        except PackageNotFoundError:
            _LOGGER.warning("pymodbus not found")
            return

        required = Version(self.PYMODBUS_VERSION)
        if installed < required:
            raise Exception(
                f"pymodbus {installed} found, please update to {self.PYMODBUS_VERSION} or higher"
            )
        _LOGGER.debug("pymodbus %s", installed)

    @property 
    def device_info_storage(self) -> dict:
        return {
            "identifiers": {(DOMAIN, f"{self._name}_battery_storage")},
            "name": f"{self._client.data.get('s_model')}",
            "manufacturer": self._client.data.get('s_manufacturer'),
            "model": self._client.data.get('s_model'),
            "serial_number": self._client.data.get('s_serial'),
        }

    @property 
    def device_info_inverter(self) -> dict:
        return {
            "identifiers": {(DOMAIN, f"{self._name}_inverter")},
            "name": f"Fronius {self._client.data.get('i_model')}",
            "manufacturer": self._client.data.get('i_manufacturer'),
            "model": self._client.data.get('i_model'),
            "serial_number": self._client.data.get('i_serial'),
            "sw_version": self._client.data.get('i_sw_version'),
            #"hw_version": f"modbus id-{self._client.data.get('i_unit_id')}",
        }
    
    def get_device_info_meter(self, id) -> dict:
        return {
            "identifiers": {(DOMAIN, f"{self._name}_meter{id}")},
            "name": f"Fronius {self._client.data.get(f'm{id}_model')} {self._client.data.get(f'm{id}_options')}",
            "manufacturer": self._client.data.get(f'm{id}_manufacturer'),
            "model": self._client.data.get(f'm{id}_model'),
            "serial_number": self._client.data.get(f'm{id}_serial'),
            "sw_version": self._client.data.get(f'm{id}_sw_version'),
            #"hw_version": f"modbus id-{self._client.data.get(f'm{id}_unit_id')}",
        }

    @property
    def hub_id(self) -> str:
        """ID for hub."""
        return self._id

    @callback
    def async_add_hub_entity(self, update_callback):
        """Listen for data updates."""
        # This is the first entity, set up interval.
        if not self._entities:
            self._unsub_interval_method = async_track_time_interval(
                self._hass, self.async_refresh_modbus_data, self._scan_interval
            )
        self._entities.append(update_callback)

    @callback
    def async_remove_hub_entity(self, update_callback):
        """Remove data update."""
        self._entities.remove(update_callback)

        if not self._entities:
            """stop the interval timer upon removal of last entity"""
            self._unsub_interval_method()
            self._unsub_interval_method = None
            self.close()

    async def async_refresh_modbus_data(self, _now: Optional[int] = None) -> bool:
        """Time to update."""

        # Timer callbacks should not build a backlog while a control write or a
        # previous slow poll owns the Modbus connection. User-initiated control
        # writes still wait on the lock and are never silently discarded.
        if self._operation_lock.locked():
            _LOGGER.debug("Skipping scheduled refresh while Modbus is busy")
            return False

        async with self._operation_lock:
            result = await self._async_refresh_modbus_data()
        await self._async_refresh_rest_data()
        return result

    async def _async_refresh_modbus_data(self) -> bool:
        """Read all configured models while holding the operation lock."""

        if not self._entities:
            return False

        update_results = []

        try:
            inverter_result = await self._client.read_inverter_data()
            update_results.append(inverter_result)
            self.online = bool(inverter_result)
        except Exception as e:
            _LOGGER.exception("Error reading inverter data", exc_info=True)
            update_results.append(False)
            self.online = False

        try:
            update_results.append(await self._client.read_inverter_status_data())
        except Exception as e:
            _LOGGER.exception("Error reading inverter status data", exc_info=True)
            update_results.append(False)

        try:
            update_results.append(await self._client.read_inverter_model_settings_data())
        except Exception as e:
            _LOGGER.exception("Error reading inverter model settings data", exc_info=True)
            update_results.append(False)

        try:
            update_results.append(await self._client.read_inverter_controls_data())
        except Exception as e:
            _LOGGER.exception("Error reading inverter model settings data", exc_info=True)
            update_results.append(False)

        if self._client.meter_configured:
            for meter_index, meter_address in enumerate(self._client._meter_unit_ids, start=1):
                try:
                    update_results.append(
                        await self._client.read_meter_data(
                            meter_prefix=f"m{meter_index}_", unit_id=meter_address
                        )
                    )
                except Exception as e:
                    _LOGGER.error(f"Error reading meter data {meter_address}.", exc_info=True)
                    update_results.append(False)

        if self._client.mppt_configured:
            try:
                update_results.append(await self._client.read_mppt_data())
            except Exception as e:
                _LOGGER.exception("Error reading mptt data", exc_info=True)
                update_results.append(False)
        
        if self._client.storage_configured:
            try:
                update_results.append(await self._client.read_inverter_storage_data())
            except Exception as e:
                _LOGGER.exception("Error reading inverter storage data", exc_info=True)
                update_results.append(False)


        # Always notify entities so availability and successful partial reads
        # are reflected even if one optional model failed.
        for update_callback in self._entities:
            update_callback()

        return any(update_results)

    async def _async_refresh_rest_data(self, force: bool = False) -> None:
        """Refresh local REST control state without polling it every scan."""
        if self._rest_client is None:
            return
        now = asyncio.get_running_loop().time()
        if not force and now < self._next_rest_refresh:
            return
        self._next_rest_refresh = now + REST_REFRESH_INTERVAL_SECONDS

        changed = False
        try:
            await self._refresh_rest_export_limit()
            changed = True
        except (FroniusRestError, ClientError, TimeoutError) as err:
            _LOGGER.warning("Unable to refresh native export-limit control: %s", err)
        except (KeyError, TypeError, ValueError):
            _LOGGER.exception("Invalid native export-limit response")
        except Exception:  # Defensive boundary around a firmware-private API.
            _LOGGER.exception("Unexpected native export-limit refresh error")

        try:
            await self._refresh_rest_remote_control()
            changed = True
        except (FroniusRestError, ClientError, TimeoutError) as err:
            _LOGGER.warning("Unable to refresh Solar.web remote control: %s", err)
        except (KeyError, TypeError, ValueError):
            _LOGGER.exception("Invalid Solar.web remote-control response")
        except Exception:  # Defensive boundary around a firmware-private API.
            _LOGGER.exception("Unexpected Solar.web remote-control refresh error")

        if changed and self._entities:
            self._notify_entities()

    @toggle_busy
    async def test_connection(self) -> bool:
        """Test connectivity"""
        try:
            return await self._client.connect()
        except Exception as e:
            _LOGGER.exception("Error connecting to inverter", exc_info=True)
            return False

    def close(self):
        """Disconnect client."""
        #with self._lock:
        self._client.close()

    @property
    def data(self):
        return self._client.data

    @property
    def meter_configured(self):
        return self._client.meter_configured

    @property
    def storage_configured(self):
        return self._client.storage_configured

    @property
    def max_discharge_rate_w(self):
        return self._client.max_discharge_rate_w

    @property
    def max_charge_rate_w(self):
        return self._client.max_charge_rate_w

    @property
    def storage_extended_control_mode(self):
        return self._client.storage_extended_control_mode

    @property
    def pv_control_configured(self) -> bool:
        """Return whether the inverter exposed a usable power-limit block."""
        max_power = self.data.get("max_power")
        return (
            isinstance(max_power, (int, float))
            and not isinstance(max_power, bool)
            and max_power > 0
            and isinstance(self.data.get("WMaxLimPct"), (int, float))
            and self.data.get("WMaxLim_Ena") in ("Disabled", "Enabled")
        )

    @property
    def inverter_connection_control_configured(self) -> bool:
        """Return whether the inverter exposed connection control."""
        return self.data.get("Conn") in ("Disabled", "Enabled")

    @property
    def rest_export_control_configured(self) -> bool:
        """Return whether authenticated native export-limit control is usable."""
        return bool(
            self._rest_client is not None
            and self.data.get("rest_export_active") is True
            and self.data.get("rest_export_soft_enabled") is True
            and isinstance(self._normal_export_limit_w, (int, float))
            and self._normal_export_limit_w > 0
        )

    async def _refresh_rest_export_limit(self):
        """Refresh native feed-in-limit state from the local REST API."""
        config = await self._rest_client.async_get_power_limits()
        active_power = config["exportLimits"]["activePower"]
        soft_limit = active_power["softLimit"]
        current_limit = int(soft_limit["powerLimit"])
        reference = int(config["visualization"]["wattPeakReferenceValue"])
        self.data["rest_export_active"] = bool(active_power["activated"])
        self.data["rest_export_soft_enabled"] = bool(soft_limit["enabled"])
        self.data["rest_export_limit_w"] = current_limit
        if self._normal_export_limit_w is None and current_limit > 0:
            self._normal_export_limit_w = current_limit
        elif self._normal_export_limit_w is None and reference > 0:
            self._normal_export_limit_w = reference
        self.data["rest_export_normal_limit_w"] = self._normal_export_limit_w
        return config

    @toggle_busy
    async def set_export_limit(self, watts: int, expected_limit: int | None = None):
        """Set a grid-export ceiling without replacing the saved normal ceiling."""
        if not self.rest_export_control_configured:
            raise RuntimeError("Native export-limit control is unavailable")
        if isinstance(watts, bool) or not isinstance(watts, int) or not 0 <= watts <= self._normal_export_limit_w:
            raise ValueError("Export allowance exceeds the saved normal export limit")
        await self._refresh_rest_export_limit()
        if not self.rest_export_control_configured:
            raise RuntimeError("Native export limiting is no longer enabled")
        current = self.data["rest_export_limit_w"]
        if expected_limit is not None and current != expected_limit:
            return False  # Another owner changed the limit; do not overwrite it.
        if current != watts:
            await self._rest_client.async_set_soft_export_limit(watts)
            await self._refresh_rest_export_limit()
            self._notify_entities()
        return True

    @property
    def rest_remote_control_configured(self) -> bool:
        """Return whether Solar.web remote-control state is available."""
        return self._rest_client is not None and isinstance(
            self.data.get("rest_remote_control_enabled"), bool
        )

    async def _refresh_rest_remote_control(self):
        """Refresh Solar.web remote-control state."""
        config = await self._rest_client.async_get_remote_control()
        self.data["rest_remote_readback_unix"] = time.time()
        self.data["rest_remote_control_enabled"] = bool(
            config["enableRemoteControl"]
        )
        self.data["rest_remote_customer_profile"] = bool(
            config["customerRemoteControlProfileActive"]
        )
        self.data["rest_remote_technician_profile"] = bool(
            config["technicianRemoteControlProfileActive"]
        )
        return config

    @toggle_busy
    async def set_battery_discharge_cap(self, watts: int) -> None:
        """Apply the cap before enabling limit mode and verify real Modbus registers."""
        if not self.storage_configured or not self.max_discharge_rate_w:
            raise RuntimeError("Battery storage control is unavailable")
        if type(watts) is not int or not 0 <= watts <= self.max_discharge_rate_w:
            raise ValueError("Battery discharge cap is outside the configured range")
        client = self._client
        if not await client.read_inverter_storage_data():
            raise RuntimeError("Battery control registers are unavailable")
        mode = client.storage_extended_control_mode
        if mode not in (0, 3, 6):
            raise RuntimeError("Another battery control mode is active")
        expected_rate = round(watts / self.max_discharge_rate_w * 100 * 100)
        if mode == 0:
            await client.set_charge_rate(100)
        await client.set_discharge_rate_w(watts)
        if not await client.read_inverter_storage_data() or self.data["storage_discharge_rate_raw"] != expected_rate:
            raise RuntimeError("Battery discharge cap readback failed")
        if mode == 0:
            await client.set_storage_control_mode(3)
            if not await client.read_inverter_storage_data():
                raise RuntimeError("Battery discharge limit mode could not be read back")
        if self.data["storage_mode_raw"] != 3 or self.data["storage_discharge_rate_raw"] != expected_rate:
            raise RuntimeError("Battery discharge limit mode could not be verified")
        self._notify_entities()

    @toggle_busy
    async def set_mode(self, mode):
        if mode == 0:
            await self._client.set_auto_mode()
        elif mode == 1:
            await self._client.set_charge_mode()
        elif mode == 2:
            await self._client.set_discharge_mode()
        elif mode == 3:
            await self._client.set_charge_discharge_mode()
        elif mode == 4:
            await self._client.set_grid_charge_mode()
        elif mode == 5:
            await self._client.set_grid_discharge_mode()
        elif mode == 6:
            await self._client.set_block_discharge_mode()
        elif mode == 7:
            await self._client.set_block_charge_mode()
        elif mode == 8:
            await self._client.set_calibrate_mode()

    @toggle_busy
    async def set_minimum_reserve(self, value):
        await self._client.set_minimum_reserve(value)

    @toggle_busy
    async def set_charge_limit(self, value):
        await self._client.set_charge_limit(value)

    @toggle_busy
    async def set_discharge_limit(self, value):
        await self._client.set_discharge_limit(value)

    @toggle_busy
    async def set_grid_charge_power(self, value):
        await self._client.set_grid_charge_power(value)
           
    @toggle_busy
    async def set_grid_discharge_power(self, value):
        await self._client.set_grid_discharge_power(value)

    @toggle_busy
    async def set_pv_output_limit_w(self, value):
        """Set the inverter output ceiling in watts."""
        await self._client.set_pv_output_limit_w(value)
        self._notify_entities()

    @toggle_busy
    async def set_pv_limit_pct(self, value):
        """Set the native SunSpec WMaxLimPct output ceiling."""
        await self._client.set_pv_limit_pct(value)
        self._notify_entities()

    @toggle_busy
    async def set_pv_limit_enabled(self, enabled: bool):
        """Enable a configured output ceiling or return to automatic output."""
        await self._client.set_pv_limit_enabled(enabled)
        self._notify_entities()

    @toggle_busy
    async def set_inverter_control_enabled(self, enabled: bool):
        """Connect the inverter or place it in fail-safe standby."""
        await self._client.set_inverter_control_enabled(enabled)
        self._notify_entities()

    @toggle_busy
    async def set_zero_export_enabled(self, enabled: bool):
        """Switch native Smart Meter-following zero export on or off."""
        if not self.rest_export_control_configured:
            raise RuntimeError("Native REST export-limit control is unavailable")
        target = 0 if enabled else int(self._normal_export_limit_w)
        config = await self._rest_client.async_set_soft_export_limit(target)
        active_power = config["exportLimits"]["activePower"]
        self.data["rest_export_active"] = bool(active_power["activated"])
        self.data["rest_export_soft_enabled"] = bool(
            active_power["softLimit"]["enabled"]
        )
        self.data["rest_export_limit_w"] = int(
            active_power["softLimit"]["powerLimit"]
        )
        self._notify_entities()

    @toggle_busy
    async def set_remote_control_enabled(self, enabled: bool):
        """Change only the Solar.web master, preserving profile choices."""
        if not self.rest_remote_control_configured:
            raise RuntimeError("Solar.web remote control is unavailable")
        config = await self._rest_client.async_set_remote_control_enabled(enabled)
        self.data["rest_remote_control_enabled"] = bool(
            config["enableRemoteControl"]
        )
        self.data["rest_remote_customer_profile"] = bool(
            config["customerRemoteControlProfileActive"]
        )
        self.data["rest_remote_technician_profile"] = bool(
            config["technicianRemoteControlProfileActive"]
        )
        self._notify_entities()

    @toggle_busy
    async def set_customer_profile_enabled(self, enabled: bool):
        if not self.rest_remote_control_configured:
            raise RuntimeError("Solar.web customer profile control is unavailable")
        await self._rest_client.async_set_customer_profile_enabled(enabled)
        await self._refresh_rest_remote_control()
        self._notify_entities()

    def _notify_entities(self):
        """Push locally verified control state to all entities."""
        for update_callback in self._entities:
            update_callback()
