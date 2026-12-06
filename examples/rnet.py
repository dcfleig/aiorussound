"""RNET smoke test for linked CAM 6.6 controllers.

Usage:
    python examples/rnet.py HOST PORT [--controllers 2] [--zones 6] [--write]

Without --write the script only reads: it fetches every zone's state, then
listens for 60 seconds and prints changes (press keypad buttons or change the
tuner to see live updates). With --write it also briefly changes zone 1 on
controller 1 (power on, volume, source, tuner tune up) and turns it back off.
"""

import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(1, os.path.join(os.path.dirname(__file__), ".."))

from aiorussound import RussoundTcpConnectionHandler
from aiorussound.rnet import RNETUpdate, RNETUpdateKind, RussoundRNETClient


async def main(args: argparse.Namespace) -> None:
    client = RussoundRNETClient(RussoundTcpConnectionHandler(args.host, args.port))

    def on_update(update: RNETUpdate) -> None:
        if update.kind is RNETUpdateKind.ZONE:
            info = client.zones[(update.controller, update.index)]
            print(
                f"Controller {update.controller} zone {update.index}: "
                f"power={info.power} source={info.source} volume={info.volume} "
                f"bass={info.bass} treble={info.treble} loudness={info.loudness} "
                f"balance={info.balance} party={info.party_mode} "
                f"dnd={info.do_not_disturb}"
            )
        elif update.kind is RNETUpdateKind.SOURCE_TEXT:
            key = (update.controller, update.index)
            print(
                f"Controller {update.controller} source {update.index}: "
                f"{client.source_text.get(key)!r} {client.source_fields.get(key, {})}"
            )
        else:
            print("Connection lost")

    client.register_state_update_callback(on_update)
    await client.connect()
    client.watch_zones(
        (c, z) for c in range(1, args.controllers + 1) for z in range(1, args.zones + 1)
    )
    await client.refresh_all()

    if args.write:
        print("Turning controller 1 zone 1 on")
        await client.set_zone_power(1, 1, True)
        await asyncio.sleep(2)
        await client.set_volume(1, 1, 15)
        await client.select_source(1, 1, 1)
        await asyncio.sleep(2)
        print("Tuner tune up")
        await client.tuner_tune_up(1)
        await asyncio.sleep(3)
        print("Turning controller 1 zone 1 off")
        await client.set_zone_power(1, 1, False)

    await client.start_polling(30)
    print("Listening for 60 seconds...")
    await asyncio.sleep(60)
    await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    parser.add_argument("--controllers", type=int, default=2)
    parser.add_argument("--zones", type=int, default=6)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--debug", action="store_true")
    cli_args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if cli_args.debug else logging.INFO)
    asyncio.run(main(cli_args))
