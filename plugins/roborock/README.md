# Roborock

Controls the robot vacuums of a Roborock account, and shows what its wet and dry vacuums, washing machines and dryers
report. One instance of the plugin is one account with all its devices, also those that others share with it.

It is a port of the Home Assistant integration `roborock` and uses the same library,
[`python-roborock`](https://github.com/python-roborock/python-roborock).

**The interface is unofficial.** Roborock has not published it and does not support its use. It was worked out from the
app, can change at any time, and Roborock may cut the access of Reeve or of your account.

**The plugin was never tried with a real device or a real account.** Its tests use the simulators of the device library,
which has none for a Q7 with a model name that contains `sc`. For such a Q7 the tests use messages made up after the
test data of the library and of Home Assistant, so expect it to be the least reliable.

## Configuration

You need an account of the Roborock app in which the devices are set up. An account of the Mi Home app does not work.

1. Enter the e-mail address of the account. Leave the region at **Find it**, unless the plugin finds no account.
2. Roborock sends a code to that address. Enter it. Reeve never needs the password.

Reeve stores what Roborock gives for the code, encrypted. It opens your whole Roborock account, so treat a backup of
Reeve like a password. When Roborock does not accept it any more, Reeve shows a problem whose repair sends a new code.
Roborock also refuses it for a while after too many requests. If the problem comes back after the repair, wait some
hours and restart the instance.

## The home network and the cloud

| Devices | How they are reached |
|---|---|
| Most robot vacuums: the S series, Q Revo, Saros and others | Over the home network, on TCP port 58867 of the vacuum. The cloud gives the list of devices, their keys and their addresses, and tells changes at once |
| Vacuums of the series Q10, and those of the series Q7 with a model name that contains `sc`, such as `roborock.vacuum.sc05` | Only through the cloud of Roborock |
| Wet and dry vacuums, washing machines, dryers | Only through the cloud of Roborock |

In the rest of this text a Q7 is one with such a model name. Other vacuums that are sold as Q7 are in the first row.

- The pool of the plugin must reach the vacuum in the home network. When it does not, the plugin uses the cloud and says
  so in its log.
- A vacuum that has no internet access closes its port in the home network after a while. Do not block its access.
- The plugin asks a vacuum in the home network every 30 seconds and a device of the cloud every 60 seconds, or every 30
  seconds while a vacuum cleans.
- A device is offline after two minutes without an answer, because many vacuums leave the network for a minute at night.

### Requests to Roborock

Roborock blocks an address that asks its cloud too often. The plugin keeps the list of devices, encrypted, and asks for
it only when it starts, and at most every 40 minutes, however often it is restarted. After you add a device in the app,
restart the instance, but not within 40 minutes of its last start. With the known list the plugin also starts while the
cloud is away.

## What is ported

| Roborock | Reeve |
|---|---|
| Robot vacuum | Vacuum: what it does, start, pause, stop, return to the dock, locate, fan speed, battery and the rooms to clean |
| Vacuum of the series Q7 or Q10 | The same without rooms |
| Wet and dry vacuum (Dyad and others) | Sensor with the battery, and its status, error, filter, roller and total cleaning time as properties |
| Washing machine and dryer (Zeo and others) | Appliance: state, program, phase, time left and error, and its settings and supplies as properties |

- **Start** goes on with a cleaning that was interrupted. Without one it cleans the chosen rooms, or everything when no
  room is chosen. Choosing other rooms and starting begins a new cleaning.
- The rooms are those of the map in use, with their names from the app. Two rooms with the same name have their number
  behind it. The choice of rooms is forgotten when the plugin restarts.
- A Q10 confirms no command. Its state follows when it reports it.
- A Q7 confirms each command, but the plugin knows of no message with which it tells its state by itself. What you do in
  the app or at the vacuum shows after up to a minute.

These have no member in Reeve and are properties of the vacuum, as far as the model has them. Workflows read them with
the block **Get Raw Device Property** and set those that can be set with **Set Raw Device Property**:

| Property | |
|---|---|
| `cleaningMode` | Can be set: `vacuum`, `vac_and_mop`, `mop` and others |
| `mopIntensity` | Can be set, not on a Q10. The words differ between the models and are listed with the property |
| `mopRoute` | Can be set, not on a Q7 or Q10. The words differ like those of the intensity |
| `cleaningRoute`, `cleaningCycles` | Only on a Q7. Can be set: `balanced` or `deep`, and `one` or `two` |
| `status`, `error`, `dockError`, `fault` | The words of the library. `fault` of a Q10 also names what is no error. A Q7 has only `status` |
| `cleaningTime`, `cleaningArea`, `cleaningProgress` | Of the current or last cleaning, not on a Q7 |
| `mainBrushLeft`, `sideBrushLeft`, `filterLeft`, `sensorsLeft`, `mopLeft`, `dockStrainerLeft`, `dockBrushLeft` | Hours until Roborock recommends to replace or clean the part, negative when that is over, which a Q7 shows as zero. Only a Q7 has `mopLeft`. A Q10 tells the hours of use instead, as `mainBrushUsed` and so on |
| `mopAttached`, `waterTankAttached`, `waterShortage`, `dirtyWaterTankFull`, `cleanWaterTankEmpty`, `cleaningFluidEmpty`, `mopDryingLeft` | The mop and the dock |
| `totalCleaningTime`, `totalCleaningArea`, `totalCleaningCount`, `lastCleaningStart`, `lastCleaningEnd` | Not on a Q7. A Q10 has the first three |

Not supported:

- Other devices of the account, such as vacuums with the protocol B01 whose model name contains neither `sc` nor `ss`.
  The log names each of them when the plugin starts.
- Controlling a wet and dry vacuum, washing machine or dryer.
- Servers of your own in place of the cloud of Roborock.

Not ported: the picture of the map and what needs the map, which are the room the vacuum is in, zones, going to a point
and choosing among several maps; the rooms of a Q7 or Q10; the faults of a Q7, several of which the library cannot read;
the routines of the app; resetting consumables; emptying the bin, washing and drying the mop; the settings of the dock;
volume, child lock, do not disturb, off-peak charging and the status light.

The package has no picture of the map because Pillow, the library that draws it, is larger than a plugin may be. The
directory `PIL` takes its place, so that the device library can be loaded.
