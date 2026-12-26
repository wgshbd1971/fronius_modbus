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
from aiohttp import ClientSession

from .froniusmodbusclient import FroniusModbusClient
from .froniusrestclient import FroniusRestClient, soft_export_limit_w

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
        self.online = False
        self._samples = {}

        self._client = FroniusModbusClient(host=host, port=port, inverter_unit_id=inverter_unit_id, meter_unit_ids=meter_unit_ids, timeout=max(3, (scan_interval - 1)))
        self._rest_client = (
            FroniusRestClient(rest_session, host, rest_username, rest_password)
            if rest_session is not None and rest_username and rest_password
            else None
        )
        self.entry = None
        self._test_active = False
        self._normal_export_limit_w = None
        self._scan_interval = timedelta(seconds=scan_interval)
        self._next_rest_refresh = 0.0
        self._next_mppt_probe = 0.0
        self._unsub_interval_method = None
        self._entities = []
        self._operation_lock = asyncio.Lock()
        self._rest_lock = asyncio.Lock()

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

        client = self._client

        async def read(source, reader, **kwargs):
            try:
                ok = await reader(**kwargs)
            except Exception:
                _LOGGER.exception("Error reading %s", source)
                ok = False
            if ok:
                self._samples[source] = time.monotonic()
            else:
                self._samples.pop(source, None)
            return bool(ok)

        self.online = await read("inverter", client.read_inverter_data)
        if self.online:
            await read("status", client.read_inverter_status_data)
            await read("settings", client.read_inverter_model_settings_data)
            await read("controls", client.read_inverter_controls_data)
            if client._meter_unit_ids:
                for index, address in enumerate(client._meter_unit_ids, 1):
                    await read(f"m{index}", client.read_meter_data,
                               meter_prefix=f"m{index}_", unit_id=address)
            if client.mppt_configured or time.monotonic() >= self._next_mppt_probe:
                self._next_mppt_probe = time.monotonic() + 300
                if await read("mppt", client.read_mppt_data):
                    client.mppt_configured = True
            if client.storage_configured:
                await read("storage", client.read_inverter_storage_data)
        else:
            self._samples.clear()
        self._notify_entities()
        return self.online

    def available(self, key):
        """A successful inverter read cannot refresh a failed sub-device."""
        if not self.online:
            return False
        if key.startswith(("m1_", "m2_", "m3_", "m4_", "m5_")):
            source = key.split("_")[0]
        elif key in ("load", "grid_status"):
            source = "m1"
        elif key.startswith("mppt") or key in ("pv_power", "storage_power"):
            source = "mppt"
        elif key in ("pv_connection", "ecp_connection", "storage_connection", "inverter_controls"):
            source = "status"
        elif key in ("Conn", "WMaxLim_Ena", "OutPFSet_Ena", "VArPct_Ena"):
            source = "controls"
        elif key == "max_power":
            source = "settings"
        elif key in ("control_mode", "charge_status", "max_charge", "soc", "charging_power",
                     "discharging_power", "minimum_reserve", "grid_charging", "ext_control_mode"):
            source = "storage"
        else:
            source = "inverter"
        now = time.monotonic()
        return all(k in self._samples and now - self._samples[k] < max(
            30, self._scan_interval.total_seconds() * 3
        ) for k in ("inverter", source))

    @property
    def has_rest(self):
        return self._rest_client is not None

    async def _async_refresh_rest_data(self, force: bool = False) -> None:
        """Refresh local REST control state without polling it every scan."""
        if self._rest_client is None:
            return
        now = asyncio.get_running_loop().time()
        if not force and now < self._next_rest_refresh:
            return
        self._next_rest_refresh = now + REST_REFRESH_INTERVAL_SECONDS

        async with self._rest_lock:
            for source, refresh in (("export", self._refresh_rest_export_limit),
                                    ("remote", self._refresh_rest_remote_control)):
                try:
                    await refresh()
                except Exception as err:
                    self.data.pop(f"rest_{source}_readback_unix", None)
                    _LOGGER.warning("Unable to refresh %s control (%s)", source, type(err).__name__)
        if self.entry and self.rest_export_control_configured:
            options = dict(self.entry.options)
            marker = options.get("export_limit_restore")
            if marker and not self._test_active:
                try:
                    await self.set_export_limit(marker["restore"], expected_limit=marker["watts"])
                except Exception:
                    _LOGGER.warning("Pending export restoration failed, retrying next poll")
                    options = dict(self.entry.options)
                else:
                    options = dict(self.entry.options)
                    if options.get("export_limit_restore") == marker:
                        options.pop("export_limit_restore", None)
            if not options.get("normal_export_limit_w"):
                options["normal_export_limit_w"] = self._normal_export_limit_w
            if options != dict(self.entry.options):
                self._hass.config_entries.async_update_entry(self.entry, options=options)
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
        return bool(self._client._meter_unit_ids)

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
            and 0 <= time.time() - self.data.get("rest_export_readback_unix", 0) < 150
            and self.data.get("rest_export_active") is True
            and self.data.get("rest_export_soft_enabled") is True
            and isinstance(self._normal_export_limit_w, (int, float))
            and self._normal_export_limit_w > 0
        )

    async def _refresh_rest_export_limit(self, config=None):
        """Refresh native feed-in-limit state from the local REST API."""
        if config is None:
            config = await self._rest_client.async_get_power_limits()
        active_power = config["exportLimits"]["activePower"]
        soft_limit = active_power["softLimit"]
        current_limit = int(soft_export_limit_w(config))
        if current_limit < 0 or type(active_power["activated"]) is not bool or type(soft_limit["enabled"]) is not bool:
            raise ValueError("Invalid export control readback")
        self.data["rest_export_readback_unix"] = time.time()
        self.data["rest_export_active"] = bool(active_power["activated"])
        self.data["rest_export_soft_enabled"] = bool(soft_limit["enabled"])
        self.data["rest_export_limit_w"] = current_limit
        if (self._normal_export_limit_w is None and current_limit > 0
                and active_power["activated"] and soft_limit["enabled"]):
            self._normal_export_limit_w = current_limit
        self.data["rest_export_normal_limit_w"] = self._normal_export_limit_w
        return config

    async def set_export_limit(self, watts: int, expected_limit: int | None = None):
        """Set a grid-export ceiling without replacing the saved normal ceiling."""
        async with self._rest_lock:
            if not self.rest_export_control_configured:
                raise RuntimeError("Native export-limit control is unavailable")
            if isinstance(watts, bool) or not isinstance(watts, int) or not 0 <= watts <= self._normal_export_limit_w:
                raise ValueError("Export allowance exceeds the saved normal export limit")
            before = await self._refresh_rest_export_limit()
            if not self.rest_export_control_configured:
                raise RuntimeError("Native export limiting is no longer enabled")
            current = self.data["rest_export_limit_w"]
            if expected_limit is not None and current != expected_limit:
                return False  # Another owner changed the limit; do not overwrite it.
            if current != watts:
                config = await self._rest_client.async_set_soft_export_limit(watts, before=before)
                await self._refresh_rest_export_limit(config)
            self._notify_entities()
            return True

    @property
    def rest_remote_control_configured(self) -> bool:
        """Return whether Solar.web remote-control state is available."""
        return (self.has_rest and isinstance(self.data.get("rest_remote_control_enabled"), bool)
                and 0 <= time.time() - self.data.get("rest_remote_readback_unix", 0) < 150)

    async def _refresh_rest_remote_control(self, config=None):
        """Refresh Solar.web remote-control state."""
        if config is None:
            config = await self._rest_client.async_get_remote_control()
        if any(type(config.get(key)) is not bool for key in (
                "enableRemoteControl", "customerRemoteControlProfileActive",
                "technicianRemoteControlProfileActive")):
            raise ValueError("Invalid remote control readback")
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
        base = self.data["max_charge"]
        if not 0 < base < 65535 or watts > base:
            raise ValueError("Invalid battery power reference")
        expected_rate = round(watts * 10000 / base)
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
        await self._client.set_mode(mode)
        self._notify_entities()

    @toggle_busy
    async def set_minimum_reserve(self, value):
        await self._client.set_minimum_reserve(value)
        self._notify_entities()

    @toggle_busy
    async def set_storage_power(self, key, value):
        await self._client.set_storage_power(key, value)
        self._notify_entities()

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

    async def set_zero_export_enabled(self, enabled: bool):
        await self.set_export_limit(0 if enabled else self._normal_export_limit_w)

    async def set_remote_control_enabled(self, enabled: bool):
        async with self._rest_lock:
            if not self.rest_remote_control_configured:
                raise RuntimeError("Solar.web remote control is unavailable")
            config = await self._rest_client.async_set_remote_control_enabled(enabled)
            await self._refresh_rest_remote_control(config)
            self._notify_entities()

    async def set_customer_profile_enabled(self, enabled: bool):
        async with self._rest_lock:
            if not self.rest_remote_control_configured:
                raise RuntimeError("Solar.web customer profile control is unavailable")
            config = await self._rest_client.async_set_customer_profile_enabled(enabled)
            await self._refresh_rest_remote_control(config)
            self._notify_entities()

    def _notify_entities(self):
        """Push locally verified control state to all entities."""
        for update_callback in self._entities:
            update_callback()
