<div align="center">

# aiorussound

####  An async python client for Russound RIO and RNET multi-zone audio systems

[**📖 Read the docs »**][docs]

[![](https://github.com/noahhusby/aiorussound/actions/workflows/publish.yml/badge.svg)](https://github.com/noahhusby/aiorussound/actions/workflows/build.yml)
[![](https://img.shields.io/github/license/noahhusby/aiorussound)](https://github.com/noahhusby/aiorussound/blob/main/LICENSE)
[![](https://img.shields.io/pypi/implementation/aiorussound
)](https://pypi.org/project/aiorussound/)
[![](https://img.shields.io/pypi/v/aiorussound
)](https://pypi.org/project/aiorussound/)
[![](https://img.shields.io/pypi/dm/aiorussound
)](https://pypi.org/project/aiorussound/)

</div>

This module implements a Python client for the Russound I/O (RIO) and RNET protocol used to control Russound audio controllers. RIO supports a superset of the RNET feature set, allows for push notifications of system changes and supports TCP/IP and RS232 communication.

## Supported Devices
- Russound MBX-PRE
- Russound MBX-AMP
- Russound MCA-C3
- Russound MCA-C5
- Russound MCA-66
- Russound MCA-88
- Russound MCA-88x
- Russound XSource (untested)
- Russound XZone4 (untested)
- Russound XZone70V (untested)
- Russound XStream-X5 (untested)
- Russound ACA-E5 (untested)
- Russound SMZ8
- Russound SMZ16-PRE

If your model is not on the list of supported devices, and everything works correctly then add it to the list by opening a pull request.

#### Which protocol should I use?

In most cases, this is already decided for you. Only a handful of devices support both protocols, and **RIO is always recommended over RNET** since it can provide real-time updates without polling.

| Device               | RNET | RIO |
|---------------------|:----:|:---:|
| Russound MBX-PRE    |      | ✅  |
| Russound MBX-AMP    |      | ✅  |
| Russound MCA-C3     | ⚠️   | ✅  |
| Russound MCA-C5     | ⚠️   | ✅  |
| Russound MCA-66     |      | ✅  |
| Russound MCA-88     |      | ✅  |
| Russound MCA-88x    |      | ✅  |
| Russound XSource    |      | ✅  |
| Russound XZone4     |      | ✅  |
| Russound XZone70    |      | ✅  |
| Russound XStream-X5 |      | ✅  |
| Russound ACA-E5     | ⚠️   | ✅  |
| Russound SMZ8       |      | ✅  |
| Russound SMZ16-PRE  |      | ✅  |
| Russound CAS44      | ✅   |     |
| Russound CAA66      | ✅   |     |
| Russound CAM6.6     | ✅   |     |
| Russound CAV6.6     | ✅   |     |

✅ = **Fully Supported**, ⚠️ = **Supported, RIO protocol preferred**



## Communication
The library supports the RIO protocol communication over TCP/IP or RS232 (Serial). 

### TCP/IP
The built-in ethernet port on the Russound device natively support the RIO protocol. **Note:** It is strongly recommended that the controller has a static IP address configured.

### RS232 (Serial)

The RS232 port must be configured to use the RIO protocol instead of the RNET protocol for the library to function properly. This can be configured using the SCS-C5 configuration tool or the controller's Web GUI.

### RNET (CAM 6.6, CAV 6.6, CAA66, CAS44)

RNET controllers only speak RNET over RS-232 (19200 8N1). Connect the serial
port of one controller directly (`RussoundSerialConnectionHandler`) or through
a network-to-serial bridge (`RussoundTcpConnectionHandler`). Linked controllers
share the RNET bus, so one connection reaches all of them; pass the controller
number (1-6) with each call.

The client decodes `0xF1` escapes, validates checksums and acknowledges every
controller reply, as the RNET protocol requires.

The serial port sees all RNET bus traffic, so the client can publish live
changes without heavy polling:

```python
async def on_event(client, event):  # keypad presses, zone power, ...
    print(event)


async def on_update(client, update):  # zone state changes
    print(update)


await client.register_event_callbacks(on_event)
await client.register_state_update_callbacks(on_update)
client.watch_zones([(1, z) for z in range(1, 7)] + [(2, z) for z in range(1, 7)])
await client.refresh_all()
await client.start_polling(30)  # optional safety net
print(client.zones[(2, 3)])
```

A CAM6.6T's internal AM/FM tuner (always source 1 of that controller) is
controlled with the `tuner_*` methods, e.g.
`await client.tuner_tune_frequency(1, "101.7")`. Station text broadcast by
tuners is kept in `client.source_text[(controller, source)]`.

Satellite (XM/Sirius) tuners on the RNET bus use the `satellite_*` methods
(categories, category channels, direct channel entry). Their channel,
title, artist and genre fields are kept in
`client.satellite[(controller, source)]`.

RNET has no documented way to read a controller's configuration. The client
reads each controller's ten custom names (`await client.get_custom_names(1)`)
and learns which name each source uses from the display updates controllers
send to keypads (`client.source_name(controller, source)`), so a source's
name is known once a zone has been switched to it.

`examples/rnet_monitor.py HOST PORT` is a read-only monitor for a live system.

## Acknowledgements
This is the continuation of the `russound_rio` package. This wouldn't be possible without the excellent work from [@wickerwaka](https://github.com/wickerwaka) and [@chphilli](https://github.com/chphilli).

[docs]: https://noahhusby.github.io/aiorussound/
