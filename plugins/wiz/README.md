# WiZ

Controls WiZ lights, plugs and fans directly over the home network, without the cloud. One instance of the plugin is one
WiZ device. "Allow local communication" has to be on in the WiZ app.

It is a port of the Home Assistant integration `wiz` and uses the same library,
[`pywizlight`](https://github.com/sbidy/pywizlight).

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

| Field | |
|---|---|
| Address | The IP address of the device. Give it a fixed one in the router |
| Signing key | Only for a device that refuses commands without one: the `udp_signing_key` from the export for local integrations in the WiZ app |

A light answers only while its wall switch is on, also when the instance starts.

## Devices

| WiZ device | In Reeve |
|---|---|
| Color light | A light with brightness, color, color temperature, scene and scene speed |
| White light | A light with brightness, color temperature, scene and scene speed |
| Dimmable light | A light with brightness, and scenes with their speed when the model has them |
| Plug | An outlet, with its power when the plug measures it |
| Ceiling fan | A fan with speed, mode (`normal`, `breeze`) and direction, and its light as a second device |
| Motion sensor paired with one of them | A sensor for occupancy. It appears when it switches the device for the first time |

A light with two heads is one light. The brightness of a light does not go below what the model can do, mostly 10 %.

Not ported are the balance between two heads and the signal strength. A color is sent the way the library mixes it, with
the warm white of the light and without its cold white. The scene Rhythm is shown when it runs but cannot be chosen.

## The network

The plugin talks to a device with UDP on its port 38899, which works from every pool that reaches the home network.

| | A pool with an address in the home network | A pool in a container or cluster network of its own |
|---|---|---|
| Commands and state | Yes | Yes |
| A change made elsewhere, such as in the WiZ app | At once, when UDP port 38900 of the pool is free and open | Within 15 seconds |
| Finding devices | Yes, as soon as there is one instance | No, enter the address |

Devices push their changes to the address of the pool, and a network of its own hides that address from them. The
plugin asks a device for its state every 15 seconds when nothing was pushed. All instances of a pool share the port. When
another program has it, such as a Home Assistant on the same computer, the instances only ask.

A scan is a broadcast, which does not leave the network it is sent in. What it finds is among the discovered devices of
Reeve. Devices that another plugin reports, such as the one for a UniFi controller, are recognized there by their hardware
address in every pool.
