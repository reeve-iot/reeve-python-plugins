import unittest
from typing import Any

import reeve
from reeve.testing import Harness, Instance

import simulator
from main import HomeWizard

SERIAL = "5c2faf000001"
LOCK = {"kind": "Enum", "tokenValue": "locked"}
UNLOCK = {"kind": "Enum", "tokenValue": "unlocked"}

GRID = {
    "energy_import_kwh": 13779.338,
    "energy_import_t1_kwh": 10830.511,
    "energy_import_t2_kwh": 2948.827,
    "energy_export_kwh": 1234.567,
    "power_w": -543,
    "power_l1_w": -676,
    "power_l2_w": 133,
    "power_l3_w": 0,
    "voltage_l1_v": 230.1,
    "voltage_l2_v": 231.2,
    "voltage_l3_v": 229.3,
    "current_a": 6,
    "current_l1_a": -4,
    "current_l2_a": 2,
    "current_l3_a": 0,
}


def external(kind: str, value: float, unit: str) -> dict[str, Any]:
    return {"unique_id": "4730", "type": kind, "timestamp": "2026-01-31T12:00:00", "value": value, "unit": unit}


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(HomeWizard, "reeve-plugin.json"))

    async def start(self, product: simulator.Device) -> Instance:
        await product.listen()
        self.addAsyncCleanup(product.close)
        instance = self.reeve.create(host="127.0.0.1", token=product.token() if product.has_v2 else None)
        await instance.start()
        return instance

    def values(self, source_id: str, *members: str) -> list[Any]:
        return [self.reeve.states[source_id].get(member) for member in members]

    def volume(self, source_id: str) -> tuple[str, str]:
        [declared] = self.reeve.devices[source_id]["unmappedProperties"]
        [volume] = self.reeve.states[source_id]["unmappedProperties"]
        self.assertEqual((declared["key"], declared["isControllable"]), (volume["key"], False))
        return volume["currentValue"], volume["unit"]

    async def test_a_p1_meter_has_the_same_devices_over_both_apis(self) -> None:
        for has_v2 in (False, True):
            with self.subTest(has_v2=has_v2):
                product = simulator.P1Meter(GRID, has_v2=has_v2)
                instance = await self.start(product)

                self.assertEqual(
                    {source_id: device["friendlyName"] for source_id, device in self.reeve.devices.items()},
                    {
                        SERIAL: "P1 meter",
                        f"{SERIAL}-export": "P1 meter export",
                        f"{SERIAL}-phase1": "P1 meter phase 1",
                        f"{SERIAL}-phase2": "P1 meter phase 2",
                        f"{SERIAL}-phase3": "P1 meter phase 3",
                    },
                )
                self.assertEqual(
                    self.values(SERIAL, "power", "energy", "current", "voltage"), [-543, 13779338, 6, None]
                )
                self.assertEqual(self.values(f"{SERIAL}-export", "power", "energy"), [543, 1234567])
                self.assertEqual(self.values(f"{SERIAL}-phase1", "power", "voltage", "current"), [-676, 230.1, -4])
                self.assertEqual(self.values(f"{SERIAL}-phase3", "power", "voltage", "current"), [0, 229.3, 0])
                self.assertNotIn("voltage", self.reeve.devices[SERIAL])
                await instance.stop()
                await product.close()

    async def test_a_single_phase_belongs_to_the_meter_itself(self) -> None:
        await self.start(
            simulator.P1Meter({"energy_import_kwh": 1, "power_w": 90, "voltage_l1_v": 230.5, "current_l1_a": 0.4})
        )

        self.assertEqual(list(self.reeve.devices), [SERIAL])
        self.assertEqual(self.values(SERIAL, "power", "energy", "voltage", "current"), [90, 1000, 230.5, 0.4])

    async def test_nothing_was_exported_yet(self) -> None:
        product = simulator.P1Meter({"energy_import_kwh": 1, "energy_export_kwh": 0, "power_w": 90})
        await self.start(product)
        before = list(self.reeve.devices)
        product.measurement |= {"energy_export_kwh": 0.001, "power_w": -10}

        await self.reeve.advance(5)

        self.assertEqual(before, [SERIAL])
        self.assertEqual(self.values(f"{SERIAL}-export", "power", "energy"), [10, 1])

    async def test_the_meters_behind_a_p1_meter(self) -> None:
        await self.start(
            simulator.P1Meter(
                {
                    "power_w": 90,
                    "external": [
                        external("gas_meter", 2569.646, "m3"),
                        external("water_meter", 123.456, "m3"),
                        external("warm_water_meter", 12.5, "m3"),
                        external("heat_meter", 3.6, "GJ"),
                        external("inlet_heat_meter", 2, "kWh"),
                        external("steam_meter", 1, "m3"),
                    ],
                }
            )
        )

        self.assertEqual(
            [device["friendlyName"] for device in self.reeve.devices.values()],
            ["P1 meter", "Gas meter", "Water meter", "Warm water meter", "Heat meter", "Inlet heat meter"],
        )
        self.assertEqual(self.volume("gas_meter_G0"), ("2569.646", "m³"))
        self.assertEqual(self.volume("water_meter_G0"), ("123.456", "m³"))
        self.assertEqual(self.values("heat_meter_G0", "energy"), [1_000_000])
        self.assertEqual(self.values("inlet_heat_meter_G0", "energy"), [2000])

    async def test_a_gas_meter_that_is_missing_for_a_while_has_no_value(self) -> None:
        product = simulator.P1Meter({"power_w": 90, "external": [external("gas_meter", 7, "m3")]})
        await self.start(product)
        product.measurement = {"external": []}

        await self.reeve.advance(5)

        self.assertIsNone(self.reeve.states[SERIAL].get("power"))
        self.assertIn("power", self.reeve.devices[SERIAL])
        self.assertIn("gas_meter_G0", self.reeve.devices)

    async def test_a_socket_is_switched_and_locked_over_both_apis(self) -> None:
        for has_v2 in (False, True):
            with self.subTest(has_v2=has_v2):
                product = simulator.EnergySocket(
                    {"energy_import_kwh": 30.511, "power_w": 543.3, "voltage_v": 231.5, "current_a": 2.3},
                    has_v2=has_v2,
                )
                socket = await self.start(product)
                states = [self.reeve.states[SERIAL]]

                for command in ({"outlet.channels[0].isOn": True}, {"outlet.childLock": LOCK}):
                    await socket.command(SERIAL, command)
                    states.append(self.reeve.states[SERIAL])
                with self.assertRaisesRegex(reeve.PluginError, "Unlock it to switch it"):
                    await socket.command(SERIAL, {"outlet.channels[0].isOn": False})
                await socket.command(SERIAL, {"outlet.childLock": UNLOCK, "outlet.channels[0].isOn": False})
                states.append(self.reeve.states[SERIAL])

                self.assertEqual(
                    [(state["channels"][0]["isOn"], state["childLock"]) for state in states],
                    [(False, "unlocked"), (True, "unlocked"), (True, "locked"), (False, "unlocked")],
                )
                self.assertEqual(
                    states[0]["power"], {"power": 543.3, "energy": 30511, "voltage": 231.5, "current": 2.3}
                )
                self.assertEqual(
                    product.commands,
                    [{"power_on": True}, {"switch_lock": True}, {"switch_lock": False}, {"power_on": False}],
                )
                await socket.stop()
                await product.close()

    async def test_a_socket_says_what_it_measures_and_has_one_channel(self) -> None:
        socket = await self.start(simulator.EnergySocket({"energy_import_kwh": 1, "power_w": 5}))

        device = self.reeve.devices[SERIAL]
        self.assertTrue({"powerWatts", "energyKWh"} <= device.keys())
        self.assertFalse({"voltageVolts", "currentAmperes"} & device.keys())
        with self.assertRaises(reeve.PluginError) as refused:
            await socket.command(SERIAL, {"outlet.channels[1].isOn": True})
        self.assertEqual(refused.exception.code, "NOT_SUPPORTED")

    async def test_a_water_meter(self) -> None:
        await self.start(simulator.WaterMeter({"active_liter_lpm": 7.5, "total_liter_m3": 17.014}))

        self.assertEqual(self.values(SERIAL, "flow"), [0.45])
        self.assertEqual(self.volume(SERIAL), ("17.014", "m³"))

    async def test_a_battery(self) -> None:
        await self.start(
            simulator.Battery(
                {
                    "energy_import_kwh": 12.3,
                    "energy_export_kwh": 10.1,
                    "power_w": 400,
                    "voltage_v": 230,
                    "current_a": 1.7,
                    "state_of_charge_pct": 62,
                    "cycles": 8,
                },
                has_v2=True,
            )
        )

        self.assertEqual(self.values(SERIAL, "batteryLevel", "power", "energy"), [62, 400, 12300])
        self.assertEqual(self.values(f"{SERIAL}-export", "power", "energy"), [0, 10100])

    async def test_a_three_phase_meter(self) -> None:
        await self.start(simulator.ThreePhaseMeter(GRID, has_v2=True))

        self.assertEqual(self.reeve.devices[f"{SERIAL}-phase2"]["friendlyName"], "kWh meter phase 2")
