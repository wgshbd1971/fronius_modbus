"""Round-trip the actual client through an in-memory SunSpec register bank."""
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

from test_control_ownership import load
from test_export_allowance import functions


class RegisterBank:
    DATATYPE = types.SimpleNamespace(UINT16="u", INT16="i")

    @staticmethod
    def convert_from_registers(regs, data_type):
        value = regs[0]
        return value - 65536 if data_type == "i" and value >= 32768 else value

    @staticmethod
    def calculate_value(value, sf, *args):
        return value * 10**sf


class StorageWrites(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fake = types.SimpleNamespace(ExtModbusClient=RegisterBank)
        with patch.dict(sys.modules, {"fronius_ownership_test.extmodbusclient": fake,
                                      "requests": types.ModuleType("requests")}):
            module = load("froniusmodbusclient")
        client = object.__new__(module.FroniusModbusClient)
        self.client = client
        client._client = RegisterBank()
        client._inverter_unit_id = 1
        client.storage_extended_control_mode = 0
        client.data = {}
        self.regs = [0] * 24
        self.regs[0] = 10240
        self.regs[10:12] = [10000, 10000]
        client.get_registers = AsyncMock(return_value=self.regs)
        client.write_registers = AsyncMock(side_effect=self.write)

    def write(self, unit_id, address, payload):
        self.regs[address - 40345] = payload[0]

    async def test_all_modes(self):
        for mode in (1, 2, 3, 4, 5, 6, 7, 0):
            await self.client.set_mode(mode)
            self.assertEqual(self.client.storage_extended_control_mode, mode)

    async def test_direction_and_units(self):
        display = functions("number.py", {"native_value"}, {})["native_value"]
        for mode, key, register, sign in (
            (1, "charge_limit", 11, 1), (2, "discharge_limit", 10, 1),
            (4, "grid_charge_power", 10, -1), (5, "grid_discharge_power", 11, -1),
        ):
            await self.client.set_mode(mode)
            entity = types.SimpleNamespace(_key=key, _hub=self.client)
            for watts in (0, 50, 100, 101, 500, 4500):
                await self.client.set_storage_power(key, watts)
                self.assertEqual(self.regs[register], round(sign * watts * 10000 / 10240) & 65535)
                self.assertEqual(self.client.storage_extended_control_mode, mode)
                self.assertEqual(display(entity), watts)

    async def test_changed_owner_and_missing_telemetry_do_not_write(self):
        self.regs[3] = 3
        for result in (self.regs, None):
            self.client.get_registers.return_value = result
            with self.assertRaises(RuntimeError):
                await self.client.set_storage_power("grid_charge_power", 500)
        self.client.write_registers.assert_not_awaited()

    async def test_failed_limit_does_not_enable_mode(self):
        self.client.write_registers.side_effect = None
        with self.assertRaises(RuntimeError):
            await self.client.set_mode(6)
        self.assertEqual(self.regs[3], 0)
        self.assertEqual(self.client.write_registers.await_count, 1)

    async def test_repeated_power_is_not_rewritten(self):
        await self.client.set_mode(4)
        await self.client.set_storage_power("grid_charge_power", 500)
        self.client.write_registers.reset_mock()
        await self.client.set_storage_power("grid_charge_power", 500)
        self.client.write_registers.assert_not_awaited()

    async def test_reserve_readback(self):
        await self.client.set_minimum_reserve(7)
        self.assertEqual(self.regs[5], 700)
        self.client.write_registers.side_effect = None
        with self.assertRaises(RuntimeError):
            await self.client.set_minimum_reserve(10)
