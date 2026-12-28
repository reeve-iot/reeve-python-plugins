# FRITZ!SmartHome

Controls the smart home devices of a FRITZ!Box directly over the home network, without the cloud. One instance of the
plugin is one FRITZ!Box with all its devices, groups and routines, which it asks for their values every 30 seconds.
Devices that you add to the box or remove from it follow by themselves.

It is a port of the Home Assistant integration `fritzbox` and uses the same library,
[`pyfritzhome`](https://github.com/hthiery/python-fritzhome).

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

Reeve finds a FRITZ!Box in the network by itself. Create a user for Reeve in the box under **System > FRITZ!Box Users**
and give the user the right **Smart Home**.

| Field | What to enter |
|---|---|
| Address | `fritz.box`, or the IP address of the box |
| User name, password | The login of that user |
| Check the certificate | Only for an address with `https://`, see below |

When the box does not accept the login any more, Reeve shows a problem whose repair asks for a new one. The plugin does
not go on trying a refused password, and it tries no login while the box blocks them after wrong ones.

### Encryption

With an address like `fritz.box` the connection is plain HTTP. The password itself is never sent, only an answer that
the box can check with it.

With `https://fritz.box` the connection is encrypted. Leave the check on when your box has a certificate of a public
authority, such as one for its MyFRITZ! name. Otherwise the FRITZ!Box makes its certificate itself, which no check
accepts. Then turn the check off: the plugin remembers the certificate that the box has at the setup and signs in only
to a device that has it.

- Nothing proves who answers during the setup itself. Set the box up in a network you trust.
- When a public authority signed the remembered certificate, the plugin accepts a renewed one without asking. The new
  one has to be signed by a public authority too and to be valid for a name that was in the old one. The address of the
  box can be another one, such as an IP address.
- When a device with any other certificate answers, the plugin connects no more and Reeve shows a problem. A box that
  was reset can have a new one. The repair shows its fingerprint, and once you confirm it the plugin goes on.
- The plugin connects to the box directly, without a proxy.
- An instance that a version before this check has made remembers the certificate at its first connection after the
  update.

## What is ported

| FRITZ!SmartHome | Reeve |
|---|---|
| Radiator control, also a group of them | Climate: measured and target temperature from 8 to 28 °C, off and heat, the presets comfort, eco and boost, both preset temperatures, holiday, child lock, battery, and as a property whether an open window was detected |
| Plug, also a group of them | Outlet: its switch, power, energy, voltage, current, child lock, and the temperature as a property |
| Lamp, also a group of them | Light: on and off, brightness, colour and colour temperature |
| Blind | Cover: position, open, close and stop |
| Button | Scene controller with an event for each press, and a sensor for the temperature and humidity |
| Repeater, energy meter, door and window contact, motion detector | Sensor: temperature, humidity, power, energy, voltage, current, contact and battery |
| Routine | Switch that turns the routine on or off |

- **Off** closes a valve for good and **boost** opens it for good, until another temperature or mode is chosen. **Heat**
  brings a closed valve back to the temperature of its schedule.
- In holiday and summer mode a radiator control cannot be controlled, and neither can a radiator control or plug that
  is locked for apps in the box.
- The box knows only when a button was pressed last. A press arrives up to 30 seconds late, and several in that time are
  one.
- A lamp that cannot show every colour gets the nearest one of those it has.
- Every detector is a contact, because the box does not say what it detects.

Not ported: templates, the next change of a schedule, the time until which a boost or an open window lasts, starting the
open window mode, error codes, the alarm of a blind, the offset of a temperature and the version of the firmware.
