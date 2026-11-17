"""Run a Bumble controller for the emulated pump and nothing else.

    tools/ble_host/run.sh controller [--bridge tcp-client:127.0.0.1:9000]

The firmware's stack comes up against it (its status line shows ble=adv).
"""

import argparse
import asyncio
import logging



from link import DEFAULT_BRIDGE, PumpLink, open_pump_controller


async def main(args):
    link = PumpLink()
    transport, _ = await open_pump_controller(link, args.bridge)
    await transport.source.terminated
    logging.info("bridge closed")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--bridge", default=DEFAULT_BRIDGE)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(main(args))
