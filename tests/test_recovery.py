"""Exercise partial outages and delayed recovery without writing to devices."""
import asyncio
import logging
import time
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from test_export_allowance import functions, hub


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_failures_are_isolated(self):
        methods = functions("hub.py", {"_async_refresh_modbus_data", "available"},
                            {"time": time, "_LOGGER": logging.getLogger(__name__)})
        c = SimpleNamespace(_meter_unit_ids=[200], storage_configured=True, mppt_configured=True)
        for group in ("inverter", "meter", "inverter_storage", "inverter_status",
                      "inverter_model_settings", "inverter_controls", "mppt"):
            setattr(c, f"read_{group}_data", AsyncMock(return_value=True))
        h = SimpleNamespace(_entities=[Mock()], _client=c, _samples={},
                            _scan_interval=timedelta(seconds=10), _notify_entities=Mock())
        poll = methods["_async_refresh_modbus_data"]
        available = methods["available"]
        await poll(h)
        self.assertTrue(available(h, "load"))
        c.read_meter_data.return_value = c.read_inverter_storage_data.return_value = False
        await poll(h)
        for key in ("m1_power", "load", "grid_status", "soc", "ext_control_mode"):
            self.assertFalse(available(h, key))
        self.assertTrue(available(h, "pv_power"))
        c.read_meter_data.return_value = True
        await poll(h)
        self.assertTrue(available(h, "grid_status"))
        h._samples["m1"] -= 31
        self.assertFalse(available(h, "grid_status"))
        c.read_inverter_data.return_value = False
        await poll(h)
        self.assertFalse(available(h, "pv_power"))

    async def test_late_rest_recovery_respects_running_test(self):
        refresh = functions("hub.py", {"_async_refresh_rest_data"}, {
            "asyncio": asyncio, "REST_REFRESH_INTERVAL_SECONDS": 60,
            "_LOGGER": Mock()})["_async_refresh_rest_data"]
        h = hub(100)
        h._refresh_rest_remote_control = AsyncMock(side_effect=TimeoutError)
        h.data["rest_remote_readback_unix"] = time.time()
        h.entry = SimpleNamespace(options={"normal_export_limit_w": 10000,
                                           "export_limit_restore": {"watts": 100, "restore": 0}})
        update = Mock(side_effect=lambda entry, options: setattr(entry, "options", options))
        h._hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=update))
        h._test_active = True
        await refresh(h, force=True)
        self.assertNotIn("rest_remote_readback_unix", h.data)
        self.assertEqual(h._rest_client.writes, [])
        h._test_active = False
        await refresh(h, force=True)
        self.assertEqual(h._rest_client.writes, [0])
        self.assertNotIn("export_limit_restore", h.entry.options)
