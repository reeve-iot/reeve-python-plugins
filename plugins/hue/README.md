# Philips Hue

Controls everything on a Hue Bridge directly over the home network, without the cloud, and uses the buttons and sensors
that are paired with it. One instance of the plugin is one bridge.

It is a port of the Home Assistant integration `hue` and uses the same library,
[`aiohue`](https://github.com/home-assistant-libs/aiohue).

It works with bridges that have API v2: the square Hue Bridge with current software, and the Hue Bridge Pro. The old
round bridge has only API v1 and is refused.

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

Enter the IP address or name of the bridge. Reeve suggests the plugin for a bridge that its mDNS discovery finds, and
enters the address. Then the plugin asks you to press the round button on the bridge, which gives it a key.

When the bridge does not accept the key any more, for example because you removed Reeve in the Hue app, Reeve shows a
problem whose repair pairs the bridge again.

### The certificate

The connection is HTTPS. The library accepts any certificate, so the plugin checks it itself: it remembers the
certificate that the bridge has when you pair it, and sends the key only to a device with that one. This means:

- Nothing proves who answers during the pairing itself. Pair the bridge in a network you trust.
- A bridge whose certificate changes is refused until you pair it again with the repair.

## What is ported

| Hue | Reeve |
|---|---|
| Lamp | A light with brightness, color, color temperature, effects and transition, as far as the lamp has them. A device with several lamps has a light for each. |
| Room and zone with lamps | A light that controls all of them together. Its scenes and smart scenes are its effects. |
| Smart plug | An outlet |
| Motion sensor, camera | A sensor with motion, temperature, illuminance and battery |
| Contact sensor | A sensor that tells whether it is open and whether someone tampered with it, with its battery |
| Dimmer switch, smart button, wall switch module, tap switch, doorbell | A scene controller with click, hold and release for each button, and its battery. The tap switch tells only clicks. |
| Dial of a tap dial switch | One more button of its scene controller, whose raw event is `clock_wise` or `counter_clock_wise` |
| Zigbee connection | A device that the bridge cannot reach is offline |

The bridge reports each change itself. When the connection breaks, the plugin connects again within a few seconds and
reads everything anew. Button presses in between are lost.

The bridge takes about ten commands per second, so the plugin sends them one after another with a tenth of a second
between them. To switch many lamps at once, use a room or a zone.

The library checks the connection every minute by renaming an entry that it adds to the bridge for this, a geofence
client whose name starts with `aiohue_`.

Not ported: the old round bridge and API v1, the single colors of a gradient strip, MotionAware areas, entertainment
areas, automations of the Hue app, switching a sensor off, the sounds of the doorbell chime, the identify and flash
commands, the behaviour after a power failure, dynamic scenes and their speed, software updates, and the option to
ignore the connection state of lamps of other makers.
