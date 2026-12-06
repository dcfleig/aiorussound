# RNET features

What the RNET client (`aiorussound.rnet`) supports. This list is shared by a
series of stacked branches; items are checked when this branch, or one it is
built on, provides them. Unchecked items are still to do or not possible.

This branch: **rnet-zone-commands** (2 of 8).

| # | Branch | Adds |
|---|--------|------|
| 1 | `rnet-harden` | framing, acks, request handling |
| 2 | `rnet-zone-commands` (this branch) | remaining zone commands, mute |
| 3 | `rnet-events` | events and live state |
| 4 | `rnet-display-text` | keypad display text, background color |
| 5 | `rnet-tuner` | internal tuner |
| 6 | `rnet-config` | read configuration, discovery |
| 7 | `rnet-config-write` | write custom names |
| 8 | `rnet-satellite` | satellite tuners |

## Connection and protocol

- [x] `RussoundRNETClient(handler)` over TCP (`RussoundTcpConnectionHandler`) or serial (`RussoundSerialConnectionHandler`) _(rnet-harden)_
- [x] `connect(announce=True)` sends the Device Restart event; `disconnect()`, `is_connected` _(rnet-harden)_
- [x] `0xF1` escape/unescape, checksum validation, frame resync (`rnet.protocol`) _(rnet-harden)_
- [x] Data handshake (`02 02`) sent for every controller reply _(rnet-harden)_
- [x] Replies matched by controller and path, one retry, `RNETTimeoutError` (in `aiorussound.exceptions`) _(rnet-harden)_
- [x] 100 ms spacing between packets _(rnet-harden)_
- [ ] Multi-packet replies joined _(rnet-config)_

## Zone state and commands (controller 1-6, zone 1-8)

- [x] `get_all_zone_info(controller, zone)` -> `RNETZoneInfo` (power, source, volume, bass, treble, loudness, balance, system on, shared source, party mode, do not disturb) _(rnet-harden)_
- [x] `set_zone_power(controller, zone, power)` _(rnet-harden)_
- [x] `set_volume(controller, zone, volume)` (0-50) _(rnet-harden)_
- [x] `select_source(controller, zone, source)` _(rnet-harden)_
- [x] `toggle_mute(controller, zone)` _(rnet-harden)_
- [x] `set_all_zones_power(power)` _(rnet-zone-commands)_
- [x] `volume_up(controller, zone)` / `volume_down(controller, zone)` _(rnet-zone-commands)_
- [x] `set_bass` / `set_treble` / `set_balance` (-10..+10) _(rnet-zone-commands)_
- [x] `set_loudness(controller, zone, on)` _(rnet-zone-commands)_
- [x] `set_turn_on_volume(controller, zone, volume)` _(rnet-zone-commands)_
- [x] `set_do_not_disturb(controller, zone, on)` _(rnet-zone-commands)_
- [x] `set_party_mode(controller, zone, PartyMode)` _(rnet-zone-commands)_
- [x] `send_keypad_event(controller, zone, key)` (`KEYPAD_*` codes) _(rnet-zone-commands)_
- [x] `send_remote_key(controller, zone, key)` (IR remote key codes) _(rnet-zone-commands)_
- [x] `bass_up` / `bass_down`, `treble_up` / `treble_down`, `balance_left` / `balance_right`, `turn_on_volume_up` / `turn_on_volume_down` (Plus/Minus step events) _(rnet-zone-commands)_
- [x] `toggle_loudness`, `toggle_do_not_disturb`, `toggle_power` _(rnet-zone-commands)_
- [x] `next_source` / `previous_source` (reads the current source, wraps around) _(rnet-zone-commands)_
- [x] `set_mute(controller, zone, mute)`, `is_muted()`, `muted` (assumed state, since RNET cannot report mute) _(rnet-zone-commands)_
- [x] `set_mute_all(mute, zones)` _(rnet-zone-commands)_
- [ ] Read mute state (RNET does not report it)
- [ ] Single-value reads (get volume, bass, ... one at a time)

## Events and live state

- [ ] `register_event_callbacks(cb)` / `unregister_event_callbacks(cb)`: `await cb(client, RNETEvent)` _(rnet-events)_
- [ ] Event `KEYPAD_KEY`: keypad button pressed (controller, zone, key) _(rnet-events)_
- [ ] Event `REMOTE_KEY`: IR remote key through a keypad _(rnet-events)_
- [ ] Event `ZONE_POWER`: controller reports a zone turned on/off _(rnet-events)_
- [ ] Event `ALL_ZONES_POWER`: All On / All Off _(rnet-events)_
- [ ] Event `CONTROLLER_RESTART` (0xD4): also refreshes that controller's watched zones _(rnet-events)_
- [ ] Event `DO_NOT_DISTURB` (0xD5): a zone's DND changed (`value` 1 = on) _(rnet-events)_
- [ ] Event `KEYPAD_SETUP` (0x05): a keypad entered setup mode (`value` = option) _(rnet-events)_
- [ ] Assumed mute follows keypad mute keys and clears on zone power, All On/Off and restarts _(rnet-events)_
- [ ] Event `OTHER`: any other event (e.g. controller-to-tuner commands, `0xC8` link broadcasts) _(rnet-events)_
- [ ] `register_state_update_callbacks(cb)` / `unregister_state_update_callbacks(cb)`: `await cb(client, RNETUpdate)` (`ZONE`, `CONNECTION`), as in the RIO client _(rnet-events)_
- [ ] `zones[(controller, zone)]` cache, `watch_zones()`, `refresh_zone()`, `refresh_all()` _(rnet-events)_
- [ ] Watched zones refresh automatically on bus activity and after our commands _(rnet-events)_
- [ ] `start_polling(interval)` / `stop_polling()` _(rnet-events)_
- [ ] `add_frame_listener(cb)` / `remove_frame_listener(cb)` for raw packets _(rnet-events)_
- [ ] Update `SOURCE_TEXT`: tuner station text changed _(rnet-tuner)_
- [ ] Update `SOURCE_NAME`: a source's name was learned _(rnet-config)_
- [ ] Update `CUSTOM_NAMES`: a controller's custom names were read or changed _(rnet-config)_
- [ ] Update `ZONE_TEXT`: text shown on a zone's keypads changed _(rnet-display-text)_
- [ ] Events 0x05, 0xD4 and 0xD5 seen on live hardware (taken from the Elve driver)
- [ ] Automatic reconnect after connection loss (left to the caller)
- [ ] Verified live on controller 2 keypads

## Keypad display text

- [ ] `display_text(text, controller=None, zone=None, flash_seconds=0, left_align=False)`: all keypads or one zone _(rnet-display-text)_
- [ ] `display_source_text(source, text, flash_seconds=0)`: keypads of zones on a source _(rnet-display-text)_
- [ ] `set_background_color(controller, zone, BackgroundColor)` / `toggle_background_color` (spec 8.9) _(rnet-display-text)_
- [ ] `zone_text[(controller, zone)]`: last text shown on each zone's keypads (from the bus and our own messages) _(rnet-display-text)_
- [ ] Tuner station text also updates `zone_text` for zones on that source _(rnet-tuner)_
- [ ] Text to one specific keypad ID

## Tuner (CAM6.6T internal tuner, source 1)

- [ ] `tuner_command(controller, event_id, source=1)` _(rnet-tuner)_
- [ ] `tuner_tune_up` / `tuner_tune_down` / `tuner_seek` _(rnet-tuner)_
- [ ] `tuner_preset_up` / `tuner_preset_down` / `tuner_select_preset` / `tuner_save_preset` _(rnet-tuner)_
- [ ] `tuner_select_bank` _(rnet-tuner)_
- [ ] `tuner_set_band(controller, TunerBand)` _(rnet-tuner)_
- [ ] `tuner_tune_frequency(controller, "101.7")` _(rnet-tuner)_
- [ ] `source_text[(controller, source)]` / `source_fields` (station text) _(rnet-tuner)_
- [ ] `tuner_scan`, `tuner_set_power`, `tuner_toggle_band` _(rnet-tuner)_
- [ ] `tuner_set_stereo` / `tuner_toggle_stereo`, `tuner_set_local` / `tuner_toggle_local` _(rnet-tuner)_
- [ ] Read current frequency/preset as numbers (only display text is broadcast)

## Controller configuration

- [ ] `get_custom_names(controller)` -> 10 names (path 4.3.0.n), cached in `custom_names` _(rnet-config)_
- [ ] `source_name(controller, source)` / `source_names`: learned from keypad display updates _(rnet-config)_
- [ ] `discover()` -> `RNETDiscovery` (controllers and zones that answer, known tuners); watches the zones _(rnet-config)_
- [ ] `tuners`: sources seen sending station text or named Tuner/Satellite _(rnet-config)_
- [ ] `set_custom_name(controller, number, name, update_keypads=False)` (verified live) _(rnet-config-write)_
- [ ] `update_keypads=True` verified on hardware
- [ ] Read a source's name without waiting for a zone to select it (location not found)
- [ ] Assign which name a source uses (location not found)
- [ ] Zone names (none found on CAM 6.6)
- [ ] Decode System branch 4.0-4.6 (4.6 looks like keypad button names)
- [ ] Check on hardware whether a CAM 6.6 answers for zones 7-8 (use `max_zones=6` until then)

## Satellite tuners (XM/Sirius)

- [ ] `satellite_category_up` / `satellite_category_down` / `satellite_select_category` _(rnet-satellite)_
- [ ] `satellite_category_channel_up` / `satellite_category_channel_down` _(rnet-satellite)_
- [ ] `satellite_select_channel(controller, channel, source)` _(rnet-satellite)_
- [ ] `satellite[(controller, source)]` -> `SatelliteInfo` (channel number and name, title, artist, genre) _(rnet-satellite)_
- [ ] Verified with a live satellite tuner
