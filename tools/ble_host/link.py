"""Connect a Bumble software controller to the emulator's HCI bridge.

The pump's firmware is the host for this controller: its HCI goes from the
emulated CYW43439 to the `hci` broker, through tools/hci_bridge.py to a TCP
port, and here. The controller sits on a Bumble LocalLink, so any other
controller on the same link (a scripted phone) can scan for it and connect.
"""

import asyncio
import logging

from bumble import hci
from bumble.controller import Controller
from bumble.core import PhysicalTransport
from bumble.link import LocalLink
from bumble.transport import open_transport

log = logging.getLogger("pump_link")

DEFAULT_BRIDGE = "tcp-client:127.0.0.1:9000"

# The address the pump's controller reports for itself (HCI_Read_BD_ADDR). The
# firmware advertises with its public address, so this is what a phone sees.
PUMP_PUBLIC_ADDRESS = "F0:F1:F2:F3:F4:F5"


class PumpLink(LocalLink):
    """A LocalLink that sends LE data from the address the connection uses.

    Bumble 0.0.236's LocalLink.send_acl_data stamps LE data with the sender's
    *random* address, whatever address the connection was made on. The pump
    advertises and connects on its public address and never sets a random one,
    so its data arrived from 00:00:00:00:00:00, matched no connection on the
    phone's side, and was dropped: every GATT request timed out. Use the
    connection's own address instead.
    """

    def send_acl_data(self, sender_controller, destination_address, transport, data):
        if transport == PhysicalTransport.LE:
            connection = sender_controller.le_connections.get(destination_address)
            destination = self.find_le_controller(destination_address)
            if connection is not None and destination is not None:
                source = connection.self_address
                asyncio.get_running_loop().call_soon(
                    lambda: destination.on_link_acl_data(source, transport, data))
                return
        super().send_acl_data(sender_controller, destination_address, transport, data)


class PumpController(Controller):
    """Bumble's controller, plus the commands BTstack sends that it lacks."""

    def on_hci_host_number_of_completed_packets_command(self, command):
        # Host-to-controller flow control: BTstack reports the ACL buffers it
        # has freed. This controller doesn't throttle what it sends the host,
        # and the command has no Command Complete, so there's nothing to do.
        return None


async def open_pump_controller(link, bridge=DEFAULT_BRIDGE, retry_s=1.0):
    """Open the bridge (retrying until it's up) and put the pump's controller
    on it, on `link`. Returns (transport, controller)."""
    while True:
        try:
            transport = await open_transport(bridge)
            break
        except (OSError, ConnectionError) as e:
            log.info("bridge at %s not up yet (%s); retrying", bridge, e)
            await asyncio.sleep(retry_s)
    controller = PumpController(
        "pump",
        host_source=transport.source,
        host_sink=transport.sink,
        link=link,
        public_address=PUMP_PUBLIC_ADDRESS,
    )
    log.info("controller attached to the pump's HCI via %s", bridge)
    return transport, controller
