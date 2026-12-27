# LG webOS TV

Controls LG TVs with webOS directly over the home network, without the cloud. One instance of the plugin is one TV. The
TV reports each change at once over a WebSocket, also one made with its remote control.

It is a port of the Home Assistant integration `webostv` and uses the same library,
[`aiowebostv`](https://github.com/home-assistant-libs/aiowebostv).

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

Turn the TV on and enter its address. The TV then asks on its screen whether it may be controlled, and somebody accepts
with its remote control. That gives the plugin a key, which Reeve stores as a secret.

| Field | |
|---|---|
| Address | The IP address or name of the TV. Give it a fixed one in the router |
| Address for switching on | Where the Wake-on-LAN packet goes, `255.255.255.255` when it is empty. See [switching on](#switching-on) |
| Allow a TV without encryption | Only for a TV with an old version of webOS that offers none. See [security](#security) |

When the TV forgets the key, for example after a reset, it asks on its screen again by itself:

- **Somebody accepts.** The TV works again, with a new key. Reeve shows a problem whose repair saves that key.
- **It is declined, or nobody answers.** The TV goes offline, and Reeve shows a problem whose repair pairs it again. The
  TV does not ask again before the repair or the next start of the instance.

Reeve suggests the plugin for a TV that the discovery host finds with SSDP.

## A TV that is off

A TV that is off mostly leaves the network. The plugin cannot tell that from a TV that is unplugged or has another
address. In all these cases:

- The TV is online in Reeve and shows as off, so that it can be switched on.
- The instance is healthy, and its health says that the TV does not answer.
- The plugin tries to connect every 10 seconds, and shows the TV a few seconds after it was switched on. Every command
  but power fails until then.

An instance starts while its TV is off.

## Switching on

A TV that is off hears nothing but Wake-on-LAN. In the settings of the TV, "Turn on via Wi-Fi", "Mobile TV On" or a
similar entry has to be on. It works with webOS 3 or later. The TV tells its hardware addresses itself, when it is paired
and at each connection.

| The pool | |
|---|---|
| Has an address in the home network | Works |
| Is in a container or cluster network of its own, like the pools that Reeve starts | Does not work with an empty address: the packet is a broadcast, which does not leave the network it is sent in |

For a pool in a network of its own, or a TV in another network, "Address for switching on" can be the broadcast address
of the home network, such as `192.0.2.255`. It works only when the computers and routers on the way forward such packets,
which most do not do unless they are told to.

Nothing answers a Wake-on-LAN packet. The command succeeds when the packet was sent, also when the TV stays off.

Switching off and everything else works from every pool that reaches the TV.

## What is ported

| Member of the media player | webOS |
|---|---|
| Power | Off with a command, on with Wake-on-LAN |
| State | `playing`, `paused` and `idle` when the app says it, otherwise `on` |
| Volume | 0 to 100. It can only be read when the sound output takes no volume, such as some soundbars |
| Mute | Not for a sound output without a volume |
| Source | The apps and the inputs with the names they have on the TV, and live TV |
| Media title | The channel, while live TV is on |
| Play, pause, stop | Of the app in the foreground |
| Next, previous | The next and previous channel on live TV, and otherwise fast forward and rewind |

Not ported, because a media player in Reeve has no member for it: the buttons of the remote control, messages on the
screen, the sound output, steps of the volume, switching the screen alone off, going to a channel by its name or number,
the picture of the app, and any other command of webOS. Apps do not tell what they play.

Not ported either: a choice of the sources that are shown, a hardware address entered by hand, and following a TV to a
new address.

## Security

The connection is encrypted. The plugin remembers the certificate of the TV at the pairing and sends the key only to a
device that has it. This means:

- Nothing proves who answers during the pairing itself. Pair the TV in a network you trust.
- A device with another certificate gets no key, and Reeve shows a problem. A reset or an update can give the TV a new
  certificate. Then pair the TV again with the repair, and accept only when this TV itself asks.
- After a key that the TV refused, the repair pairs the known TV. It tells you before it trusts another certificate.
- An instance that a version before this check has made remembers the certificate at its first connection after the
  update.
- A TV with an old version of webOS can offer no encryption, and the key then crosses the network as plain text. The
  plugin does that only when **Allow a TV without encryption** is on. An instance that a version before this check has
  made goes on with such a TV, and its health says what to do. Once a TV has answered with encryption, the plugin uses
  nothing else for it.

The key gives control over the TV and nothing else.
