"""Read-only RNET monitor for linked controllers.

Usage:
    python examples/rnet_monitor.py HOST PORT [--controllers 2] [--zones 6]

Reads every zone's state, then prints zone changes and bus events for
--seconds (default 60). Press keypad buttons or change the tuner station to
see live updates.
"""

import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(1, os.path.join(os.path.dirname(__file__), ".."))

from aiorussound import RussoundTcpConnectionHandler
from aiorussound.rnet import (
    RNETEvent,
    RNETUpdate,
    RNETUpdateKind,
    RussoundRNETClient,
)


async def main(args: argparse.Namespace) -> None:
    client = RussoundRNETClient(RussoundTcpConnectionHandler(args.host, args.port))

    async def on_update(_client: RussoundRNETClient, update: RNETUpdate) -> None:
        if update.kind is RNETUpdateKind.CONNECTION:
            print("Connection lost")
            return
        if update.kind is RNETUpdateKind.CUSTOM_NAMES:
            print(
                f"Controller {update.controller} custom names: "
                f"{client.custom_names[update.controller]}"
            )
            return
        if update.kind is RNETUpdateKind.SOURCE_NAME:
            print(
                f"Controller {update.controller} source {update.source} is named "
                f"{client.source_name(update.controller, update.source)!r}"
            )
            return
        if update.kind is RNETUpdateKind.SOURCE_TEXT:
            key = (update.controller, update.source)
            print(
                f"Controller {update.controller} source {update.source}: "
                f"{client.source_text.get(key)!r} {client.source_fields.get(key, {})}"
            )
            return
        info = client.zones[(update.controller, update.zone)]
        print(
            f"Controller {update.controller} zone {update.zone}: "
            f"power={info.power} source={info.source} volume={info.volume} "
            f"bass={info.bass} treble={info.treble} loudness={info.loudness} "
            f"balance={info.balance} party={info.party_mode} "
            f"dnd={info.do_not_disturb}"
        )

    async def on_event(_client: RussoundRNETClient, event: RNETEvent) -> None:
        print(f"Event: {event}")

    await client.register_state_update_callbacks(on_update)
    await client.register_event_callbacks(on_event)
    await client.connect()
    client.watch_zones(
        (c, z) for c in range(1, args.controllers + 1) for z in range(1, args.zones + 1)
    )
    for controller in range(1, args.controllers + 1):
        await client.get_custom_names(controller)
    await client.refresh_all()
    await client.start_polling(30)
    print(f"Listening for {args.seconds} seconds...")
    await asyncio.sleep(args.seconds)
    await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    parser.add_argument("--controllers", type=int, default=2)
    parser.add_argument("--zones", type=int, default=6)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--debug", action="store_true")
    cli_args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if cli_args.debug else logging.INFO)
    asyncio.run(main(cli_args))
