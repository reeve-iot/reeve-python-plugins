# Shelly

Controls Shelly relays, plugs, lights and covers and uses their inputs, meters and sensors directly over the home
network, without the cloud. One instance of the plugin is one Shelly device.

It is a port of the Home Assistant integration `shelly` and uses the same library,
[`aioshelly`](https://github.com/home-assistant-libs/aioshelly).

It works with devices of generation 2 and later: Plus, Pro, Gen3 and Gen4. These are refused:

- Devices of generation 1, such as Shelly 1, Shelly 2.5 and the first Shelly Plug S. They speak another protocol.
- Devices that sleep on a battery, such as the H&T and Smoke models. They call the smart home when they wake up, and a
  plugin cannot receive that.

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

Enter the IP address or name of the device. Reeve suggests the plugin for a device that its mDNS discovery finds, and
enters the address. The plugin asks for a password only when the device is protected with one.

When the device does not accept the password any more, Reeve shows a problem whose repair takes the new one. The plugin
tries a refused password once and then waits for the repair.

The connection is plain HTTP, as Shelly devices offer it. The password itself is never sent over it.

## What is ported

| Shelly | Reeve |
|---|---|
| Relay | A switch, or with a meter an outlet with power, energy, voltage and current |
| Relay that is set to "Lights" in the Shelly app | A light that can be on or off |
| Dimmer, CCT, RGB, RGBW and RGBCCT light | A light with brightness and transition, and with color and color temperature as far as it has them |
| Cover | A cover with open, close and stop. After its calibration it has a position, and with slats a tilt. |
| Meter of a light or a cover | A sensor of its own, "… power" |
| Energy meter with one phase (`em1`, `pm1`) | A sensor with power, energy, voltage and current |
| Energy meter with three phases (`em`) | A sensor for the total and one for each phase |
| Energy that goes back to the grid | A sensor of its own, "… export", from the first returned energy on |
| Input that is set to "Button" | A button of a scene controller with click, double click, triple click, hold and release |
| Temperature, humidity, illuminance, voltmeter, battery, flood, motion, occupancy, presence and presence zones | A sensor. The values with the same number in the device are one sensor. |
| Smoke detector that stays connected | A smoke detector |

A device with several channels has a device in Reeve for each, with the name that the channel has in the Shelly app or a
number. A relay that works for a cover or a thermostat is not a switch.

The device reports each change itself. While a cover moves, the plugin asks for its position every second. When the
connection breaks, the plugin connects again at once and then every 15 seconds. Button presses in between are lost.

Not ported: inputs that are set to "Switch" or are analog or counters, thermostats, radiator valves, irrigation and
water valves, the EV charger, the fragrance diffuser Cury, LED strips with effects (`ledstrip`), cameras and media
players, the BLU gateway and everything behind it, scripts, virtual components, key-value storage, firmware updates,
restarts, muting an alarm, apparent and reactive power, power factor, frequency, the temperature of the device itself,
Wi-Fi strength and uptime.

## Packages that are left out

The library names packages for Bluetooth scanners and for mDNS that this plugin does not use, and one of them brings
PyRIC, which is under the GPL. `pyproject.toml` leaves them out with `override-dependencies`, and
`tests/test_packages.py` checks that they are not in the lock and that the plugin runs without them.
