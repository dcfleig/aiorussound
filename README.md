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
share the RNET bus, so one connection reaches all of them.

```python
from aiorussound import RussoundTcpConnectionHandler
from aiorussound.rnet import RussoundRNETClient

client = RussoundRNETClient(RussoundTcpConnectionHandler("192.0.2.10", 2000))
client.register_state_update_callback(print)
await client.connect()
client.watch_zones([(1, z) for z in range(1, 7)] + [(2, z) for z in range(1, 7)])
await client.refresh_all()
await client.start_polling(30)  # safety net; bus traffic triggers refreshes too

await client.set_zone_power(2, 3, True)  # controller 2, zone 3
await client.set_volume(2, 3, 20)        # 0-50 (keypads show 0-100)
await client.tuner_tune_frequency(1, "101.7")  # CAM6.6T internal tuner
print(client.zones[(2, 3)], client.source_text.get((1, 1)))
```

The client acknowledges every controller reply, decodes `0xF1` escapes,
validates checksums, and keeps the latest tuner text per source. RNET has no
way to read mute state, so `toggle_mute` is fire-and-forget.
`examples/rnet.py HOST PORT` is a read-only smoke test for a live system.

## Acknowledgements
This is the continuation of the `russound_rio` package. This wouldn't be possible without the excellent work from [@wickerwaka](https://github.com/wickerwaka) and [@chphilli](https://github.com/chphilli).

[docs]: https://noahhusby.github.io/aiorussound/
