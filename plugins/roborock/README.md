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

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

You need an account of the Roborock app in which the devices are set up. An account of the Mi Home app does not work.

1. Enter the e-mail address of the account. Leave the region at **Find it**, unless the plugin finds no account.
2. Roborock sends a code to that address. Enter it. Reeve never needs the password.

Reeve stores what Roborock gives for the code, encrypted. It opens your whole Roborock account, so treat a backup of
Reeve like a password. When Roborock does not accept it any more, Reeve shows a problem whose repair sends a new code.
Roborock also refuses it for a while after too many requests. The plugin then leaves the connection for messages alone
for six hours before each new try, and takes the problem back when one works. A repair or a restart tries at once, so if
the problem comes back after the repair, wait instead.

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
  The log and the health of the instance name it.
- A command to a vacuum in the home network that gets no answer is sent again through the cloud, and fails after 20
  seconds.
- After a long outage it can take a while until a vacuum is back. The pauses between two tries grow, to 10 minutes for
  the home network, to 30 minutes for a device that did not answer since the start, and to 6 hours for the connection to
  the cloud. A restart of the instance tries at once.
- Reeve runs an instance once, whatever the number of its replicas. While it replaces a pool process that hangs, both can
  use the account for a moment. The plugin closes its connections as soon as Reeve tells it that it has lost them.

### Requests to Roborock

Roborock blocks an address that asks its cloud too often. The plugin keeps the list of devices, encrypted, and asks for
it only when it starts, and at most every 40 minutes, however often it is restarted. The same goes for the names of
rooms that the list lacks, which are those of a shared vacuum. Only a start that is given up before the answer came asks
again, up to three times in 40 minutes. If every start is given up, that can be about 108 times a day, more than the 40
that the library allows itself. When Reeve cannot store the time of a question, the plugin does not ask it and goes on
with what it knows. After you add a device in the app, restart the instance, but not within 40 minutes of its last
start. With the known list the plugin also starts while the cloud is away.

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
- A Q10 confirms no command. The plugin asks for its state afterwards and fails the command when that does not show it
  within 10 seconds. The vacuum may still follow it.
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
| `status`, `error`, `dockError`, `fault` | The words of the library. `fault` of a Q7 or Q10 also names what is no error. They have no `error`. A code that the library does not know is `unknown` |
| `cleaningTime`, `cleaningArea`, `cleaningProgress` | Of the current or last cleaning, not on a Q7 |
| `mainBrushLeft`, `sideBrushLeft`, `filterLeft`, `sensorsLeft`, `mopLeft`, `dockStrainerLeft`, `dockBrushLeft` | Hours until Roborock recommends to replace or clean the part, negative when that is over, which a Q7 shows as zero. Only a Q7 has `mopLeft`. A Q10 tells the hours of use instead, as `mainBrushUsed` and so on |
| `mopAttached`, `waterTankAttached`, `waterShortage`, `dirtyWaterTankFull`, `cleanWaterTankEmpty`, `cleaningFluidEmpty`, `mopDryingLeft` | The mop and the dock |
| `totalCleaningTime`, `totalCleaningArea`, `totalCleaningCount`, `lastCleaningStart`, `lastCleaningEnd` | Not on a Q7. A Q10 has the first three |

**A Q7 that is stuck** shows the activity **Error** while it stands, and `fault` says why, for example `robot_trapped`.
That goes for the codes 500 to 699 of the library's table, which are faults of the vacuum itself, except `low_battery`,
`low_battery_shutdown`, `long_sleep` and `map_changed`. The other codes are notices about a cleaning, such as
`cleaning_complete` or `cannot_reach_target`, and do not change the activity. A code without a word in the table is
named by its number, as `fault_504` or `unknown (4711)`, and `none` appears only when the vacuum reports no fault. Where
the line between faults and notices lies was read from the texts of the table and not tried on a vacuum.

**A Q7 that never comes online** although it works in the app may be a model that does not know one of the values the
plugin asks for and refuses the whole question. Whether there is such a model is not known. The health of the instance
names this possibility. Please report the model.

Not supported:

- Other devices of the account, such as vacuums with the protocol B01 whose model name contains neither `sc` nor `ss`.
  The log names each of them when the plugin starts.
- Controlling a wet and dry vacuum, washing machine or dryer.
- Servers of your own in place of the cloud of Roborock.

Not ported: the picture of the map and what needs the map, which are the room the vacuum is in, zones, going to a point
and choosing among several maps; the rooms of a Q7 or Q10; the routines of the app; resetting consumables; emptying the
bin, washing and drying the mop; the settings of the dock; volume, child lock, do not disturb, off-peak charging and the
status light. Home Assistant also discovers a vacuum by the first half of its hardware address, `24:9E:7D` and
`B0:4A:39`. The plugin goes by the name `roborock-` alone.

The package has the device library without its part that reads and draws maps: the plugin shows none, and a file in that
part refers to a project under GPL-3.0-or-later, from which nothing is used here. The module `maps.py` takes its place.
The package `protobuf`, which only that part uses, is not shipped either. Pillow, which draws the pictures, is larger
than a plugin may be, and the directory `PIL` takes its place, so that the device library can be loaded.
