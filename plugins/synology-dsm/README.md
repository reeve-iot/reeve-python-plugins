# Synology NAS

Shows the state of a Synology NAS with DSM directly over the home network, without the cloud. One instance of the plugin
is one NAS with its volumes and disks. It asks the NAS every 15 minutes, as Home Assistant does, so that its disks can
sleep as long as before.

It is a port of the Home Assistant integration `synology_dsm` and uses the same library,
[`py-synologydsm-api`](https://github.com/mib1185/py-synologydsm-api).

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

Reeve suggests the plugin for a NAS that its SSDP discovery finds, and enters the address.

| Field | What to enter |
|---|---|
| Address | The name or IP address of the NAS. The plugin uses HTTPS on port 5001. For anything else enter the whole address, such as `https://nas.example:8443` or `http://192.0.2.20:5000` |
| User name, password | A user of the NAS in the group **administrators**. DSM shows its state to nobody else |
| Check the certificate | On at first, see [below](#encryption) |
| Code | Only for a user with two-factor authentication: the six digits of the authenticator app |

Create a user of its own for Reeve. In DSM you can deny this user all shared folders.

The code is needed once. The NAS then gives Reeve a token as a trusted device with the name "Reeve", and does not ask it
again.

A NAS blocks an address after some wrong logins, so the plugin does not go on trying a login that was refused. It goes
offline, and Reeve shows a problem whose repair asks for the login, and for a new code when the NAS wants one.

### Encryption

Leave the check on when your NAS has a certificate of a public authority, such as Let's Encrypt, and enter the name in
that certificate as the address. Most NAS make their certificate themselves, which no check accepts. Then turn the check
off: the plugin remembers the certificate that the NAS has at the setup and sends the password only to a device that has
it.

- Nothing proves who answers during the setup itself. Set the NAS up in a network you trust.
- When a public authority signed the remembered certificate, the plugin accepts a renewed one without asking. The new
  one has to be signed by a public authority too and to be valid for a name that was in the old one. The address of the
  NAS can be another one, such as an IP address.
- When a device with any other certificate answers, the plugin connects no more and Reeve shows a problem. A NAS that
  made a new certificate or was reset has another one. The repair shows its fingerprint, and once you confirm it the
  plugin goes on.
- An instance that a version before this check has made remembers the certificate at its first connection after the
  update.

With an address that begins with `http://` the password crosses the network as it is.

## What is ported

Each device is a sensor. Values for which a sensor of Reeve has no member are properties of the device, which workflows
can read.

| DSM | Reeve |
|---|---|
| NAS | Temperature. Properties: load of the processor, load average of 15 minutes, memory usage, upload and download, result of the Security Advisor, version of DSM, whether an update is available and which one |
| Volume | The average temperature of its disks. Properties: status, used space in percent and in TB, size |
| Disk | Temperature. Properties: status, S.M.A.R.T. status, too many bad sectors, life nearly used up |
| Restart, shut down | Actions of the instance in the administration of Reeve, which ask before they do it. No automation can start them |

A value that the NAS does not know, or not at the moment, is empty.

Not ported:

- Surveillance Station with its cameras and the home mode, the photos, and the NAS as a place for backups.
- External USB disks: asking for them wakes them up.
- Updates of packages, and installing an update of DSM.
- The mode of the fans, the uptime, the size of the memory and of the swap space, the load averages of one and five
  minutes, the parts of the processor load, the highest temperature in a volume, and the single checks of the Security
  Advisor.
- A UPS at the NAS, which the library does not know.
