"""The native watt cap must take effect before enabling discharge limit mode."""
import types
import unittest
from unittest.mock import AsyncMock, Mock

from test_export_allowance import functions


class DischargeCapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cap = functions('hub.py', {'set_battery_discharge_cap'}, {})['set_battery_discharge_cap']
        self.data = {'max_charge': 10000, 'storage_mode_raw': 0, 'storage_discharge_rate_raw': 10000}
        self.writes = []
        self.client = types.SimpleNamespace(storage_extended_control_mode=0)
        self.client.read_inverter_storage_data = AsyncMock(return_value=True)
        self.client.set_charge_rate = AsyncMock()
        self.client.set_discharge_rate_w = AsyncMock(side_effect=self.write_rate)
        self.client.set_storage_control_mode = AsyncMock(side_effect=self.write_mode)
        self.hub = types.SimpleNamespace(storage_configured=True, max_discharge_rate_w=10000,
                                         data=self.data, _client=self.client, _notify_entities=Mock())
        self.set_cap = types.MethodType(cap, self.hub)

    async def write_rate(self, value):
        self.writes.append(('rate', value))
        self.data['storage_discharge_rate_raw'] = value

    async def write_mode(self, value):
        self.writes.append(('mode', value))
        self.data['storage_mode_raw'] = value

    async def test_auto_enters_limited_mode_with_the_cap_already_verified(self):
        await self.set_cap(500)
        self.assertEqual(self.writes, [('rate', 500), ('mode', 3)])
        self.assertEqual(self.client.read_inverter_storage_data.await_count, 3)

    async def test_failed_cap_readback_leaves_auto_mode_alone(self):
        self.client.set_discharge_rate_w = AsyncMock()
        with self.assertRaises(RuntimeError):
            await self.set_cap(500)
        self.client.set_storage_control_mode.assert_not_awaited()

    async def test_grid_charge_owner_is_left_alone(self):
        self.client.storage_extended_control_mode = 4
        with self.assertRaises(RuntimeError):
            await self.set_cap(500)
        self.assertFalse(self.writes)

    async def test_existing_cap_can_be_reduced_to_zero_without_mode_change(self):
        self.client.storage_extended_control_mode = 3
        self.data['storage_mode_raw'] = 3
        await self.set_cap(0)
        self.assertEqual(self.writes, [('rate', 0)])
