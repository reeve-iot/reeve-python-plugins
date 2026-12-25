# Android TV Remote

Controls TVs and streaming players with Android TV or Google TV directly over the home network, without the cloud and
without the developer options of the TV. One instance of the plugin is one TV. The TV reports each change at once, also
one made with its remote control.

It is a port of the Home Assistant integration `androidtv_remote` and uses the same library,
[`androidtvremote2`](https://github.com/tronikos/androidtvremote2).

## Configuration

Turn the TV on and enter its address. The TV then shows a code of six characters, 0 to 9 and A to F. Enter it in Reeve.

| Field | |
|---|---|
| Address | The IP address or name of the TV. Give it a fixed one in the router |
| Code | What the TV shows. A mistyped one can be corrected |

Reeve suggests the plugin for a TV that its mDNS discovery finds, and enters the address.

**Enter the code right away.** It belongs to one connection between the plugin and the TV. Reeve ends the process of a
plugin that nothing has used for about 30 seconds, and that connection with it. A pool with several replicas can also
hand the code to another replica than the one that is connected. In both cases the TV shows a new code, and Reeve asks
for that one. When that goes on in a pool with several replicas, pair the TV in a pool with one.

Editing the configuration asks for the address again and then for two settings:

| Field | |
|---|---|
| Apps | Names for apps, one `name = id` in each line. See [apps](#apps) |
| Show the current app | On at first. Turn it off when the TV tells you to use the keyboard on your phone: to learn the current app, the plugin has to act as a keyboard |

When the TV forgets Reeve, for example after a reset, it goes offline and Reeve shows a problem whose repair pairs it
again. The repair keeps the settings and refuses another TV that has taken the address.

## A TV that is off

| The TV | |
|---|---|
| Stays in the network when it is off | It is online in Reeve and off, and can be switched on |
| Leaves the network when it is off | It is offline in Reeve, and nothing here can switch it on |

Many TVs have a setting for that, such as "Networked standby", "Network standby" or "Quick start".

The plugin cannot tell a TV that left the network from one that is unplugged or has another address. In all these cases
the instance is healthy, its health says that the TV does not answer, and the plugin tries to connect every 10 seconds.
An instance starts while its TV is away.

## Apps

The media player shows the id of the current app, or the name that the settings give it. To find an id, start the app at
the TV and read it in Reeve.

An app starts by its name in the settings, by its id, or by a link that an app at the TV opens:

```text
Netflix = com.netflix.ninja
YouTube = com.google.android.youtube.tv
Our channel = https://www.youtube.com/@example
```

The TV does not say whether an app started. The current app shows it.

## What is ported

| Member of the media player | Android TV |
|---|---|
| Power | The power key, pressed only when it changes something |
| State | `on` or `off` |
| Volume | 0 to 100. The TV has only keys for louder and quieter, so the plugin presses them until the volume is reached, and the TV may show its volume bar |
| Mute | The mute key, pressed only when it changes something |
| Source | The current app, and starting one |
| Play, pause, stop, next, previous | The media keys. What they do is up to the app |

Power, volume and mute fail when the TV does not report the change within 5 seconds after a key.

A TV that leaves the volume to an amplifier or a soundbar tells no volume. Volume and mute can then not be set.

Not ported, because a media player in Reeve has no member for it: the other buttons of the remote control such as the
arrows, OK, Back and Home, single steps of the volume, entering text, voice, going to a channel by its number, and the
names and pictures of the apps. The TV does not tell what an app plays or whether it is paused.

Not ported either: following a TV to a new address.

## Security

The connection is encrypted. The plugin makes a certificate and a key of its own for each pairing, and the TV knows
Reeve by them. Reeve stores them as a secret. The plugin keeps them in memory only and writes them neither to a file nor
to its log. They give control over the TV and nothing else, and the key never goes over the network.

The certificate of the TV is one that it made itself, and the library does not check it. So the plugin cannot tell the
TV from another device that has taken its address. While a TV is paired, the code protects against such a device.
