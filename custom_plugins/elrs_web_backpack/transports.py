"""
Transports that carry MSP packets to an ExpressLRS backpack.

``BrowserTransport`` is the point of this plugin: the backpack is plugged
into the *operator's PC*, and the packets travel

    RotorHazard server -> socket.io -> browser (Web Serial) -> USB -> ESP

so the radio sits next to the race director instead of next to the timer,
within reach of pilots sitting far from the gate.

``SerialTransport`` keeps the classic behaviour (backpack plugged into the
machine running RotorHazard) and can run at the same time as the browser
transport, giving two transmitters covering the field.
"""

import base64
import logging
from dataclasses import dataclass, field
from time import monotonic
from typing import Callable, Dict, List, Optional

import gevent
import gevent.queue
from gevent.queue import Empty, Queue

from .msp import MSPPacket

logger = logging.getLogger(__name__)

# socket.io message names shared with static/elrs_web_backpack.js
EV_TX = "ewb_tx"  # server -> browser: bytes for the backpack
EV_RX = "ewb_rx"  # browser -> server: bytes from the backpack
EV_HELLO = "ewb_hello"  # browser -> server: serial port opened
EV_BYE = "ewb_bye"  # browser -> server: serial port closed
EV_PING = "ewb_ping"  # browser -> server: still here (every 2 s)
EV_STATE = "ewb_state"  # server -> browser: link status snapshot
EV_GET_STATE = "ewb_get_state"  # browser -> server: send me a snapshot
EV_ACTION = "ewb_action"  # browser -> server: run a backpack action

#: a browser that has not pinged for this long is considered gone
CLIENT_STALE_S = 7.0
#: outgoing packets queued within this window are sent as one socket message
COALESCE_S = 0.02
#: never put more than this many bytes into a single socket message
MAX_CHUNK_BYTES = 1024
#: baud rate of the backpack's serial link
BAUD_RATE = 460800


@dataclass
class BrowserClient:
    """
    A browser that currently holds an open serial port to a backpack
    """

    id: str
    label: str
    last_seen: float
    version: Optional[str] = None
    rx_bytes: int = 0
    tx_bytes: int = 0

    def as_dict(self, now: float) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "age": round(now - self.last_seen, 1),
            "version": self.version,
            "rx_bytes": self.rx_bytes,
            "tx_bytes": self.tx_bytes,
        }


class BrowserTransport:
    """
    Ships MSP packets to every browser that has a backpack open over the
    Web Serial API, and feeds whatever those browsers read back into the
    plugin's receive queue.
    """

    def __init__(
        self,
        rhapi,
        receive_queue: Queue,
        on_state_change: Optional[Callable[[], None]] = None,
    ) -> None:
        self._rhapi = rhapi
        self._receive_queue = receive_queue
        self._on_state_change = on_state_change

        self._send_queue: Queue = Queue()
        self._parse_queue: Queue = Queue()
        self._clients: Dict[str, BrowserClient] = {}
        #: when each client id was last connected -- survives on_bye, so a
        #: page navigation (bye + hello within a second) is not announced
        #: like a brand-new transmitter
        self._last_seen: Dict[str, float] = {}
        self._greenlets: List[gevent.Greenlet] = []
        self._enabled = False
        self._tx_packets = 0
        self._tx_bytes = 0
        #: optional provider merged into state snapshots, e.g. the server's
        #: own serial transport, so browsers know the port is already taken
        self.extra_state: Optional[Callable[[], dict]] = None

    #
    # Lifecycle
    #

    def start(self) -> None:
        """
        Spawns the sender, parser and watchdog greenlets
        """
        if self._greenlets:
            return

        self._enabled = True
        self._greenlets = [
            gevent.spawn(self._sender),
            gevent.spawn(self._parser),
            gevent.spawn(self._watchdog),
        ]
        logger.info("Browser backpack transport started")

    def stop(self) -> None:
        """
        Stops the transport and forgets every browser
        """
        self._enabled = False
        for greenlet in self._greenlets:
            greenlet.kill(block=False)
        self._greenlets = []
        self._clients.clear()
        self._drain()
        self.broadcast_state()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def connected(self) -> bool:
        """
        True while at least one browser is holding a backpack open
        """
        return self._enabled and bool(self._live_clients())

    @property
    def clients(self) -> List[BrowserClient]:
        return self._live_clients()

    def describe(self) -> str:
        clients = self._live_clients()
        if not clients:
            return "no browser transmitter"
        return ", ".join(client.label for client in clients)

    #
    # Sending
    #

    def submit(self, packet: MSPPacket) -> None:
        """
        Queues a packet for transmission

        :param packet: The packet to send
        """
        if self.connected:
            self._send_queue.put(packet)

    def _drain(self) -> None:
        while not self._send_queue.empty():
            try:
                self._send_queue.get_nowait()
            except Empty:
                break

    def _sender(self) -> None:
        """
        Coalesces queued packets into socket messages.

        A single OSD update is a burst of small packets (clear, one per row,
        display); sending each in its own socket.io frame would multiply the
        round trips for no reason, so packets queued within ``COALESCE_S``
        travel together.
        """
        while True:
            packet: MSPPacket = self._send_queue.get()
            buffer = bytearray(packet.get_packet())
            count = 1
            deadline = monotonic() + COALESCE_S

            while len(buffer) < MAX_CHUNK_BYTES:
                timeout = deadline - monotonic()
                if timeout <= 0:
                    break
                try:
                    nxt: MSPPacket = self._send_queue.get(timeout=timeout)
                except Empty:
                    break
                buffer += nxt.get_packet()
                count += 1

            if not self.connected:
                # every browser went away while we were batching
                continue

            self._tx_packets += count
            self._tx_bytes += len(buffer)
            payload = {"d": base64.b64encode(bytes(buffer)).decode("ascii")}
            try:
                self._rhapi.ui.socket_broadcast(EV_TX, payload)
            except Exception:
                logger.exception("Failed to broadcast backpack data to browsers")

    #
    # Receiving
    #

    def _parser(self) -> None:
        """
        Turns the byte chunks reported by browsers back into MSP packets
        """

        def chunks():
            while True:
                yield self._parse_queue.get()

        for packet in MSPPacket.packets_from_chunks(chunks()):
            try:
                self._receive_queue.put_nowait(packet)
            except gevent.queue.Full:
                logger.warning("Backpack receive queue full; packet dropped")

    #
    # Client bookkeeping
    #

    def _live_clients(self) -> List[BrowserClient]:
        now = monotonic()
        return [
            client
            for client in self._clients.values()
            if now - client.last_seen <= CLIENT_STALE_S
        ]

    def _touch(self, client_id: Optional[str], label: str = "") -> Optional[BrowserClient]:
        if not client_id:
            return None

        client = self._clients.get(client_id)
        if client is None:
            client = BrowserClient(id=client_id, label=label or client_id, last_seen=monotonic())
            self._clients[client_id] = client
        else:
            client.last_seen = monotonic()
            if label:
                client.label = label
        self._last_seen[client_id] = client.last_seen
        return client

    def _watchdog(self) -> None:
        """
        Drops browsers that stopped pinging and reports the change
        """
        was_connected = False
        while True:
            gevent.sleep(2)

            now = monotonic()
            stale = [
                client_id
                for client_id, client in self._clients.items()
                if now - client.last_seen > CLIENT_STALE_S
            ]
            for client_id in stale:
                client = self._clients.pop(client_id)
                logger.info("Browser transmitter lost: %s", client.label)
                self._notify(f"ELRS backpack transmitter lost: {client.label}")

            is_connected = self.connected
            if stale or is_connected != was_connected:
                if not is_connected:
                    self._drain()
                self.broadcast_state()
                self._changed()
            was_connected = is_connected

    def _changed(self) -> None:
        if self._on_state_change is not None:
            try:
                self._on_state_change()
            except Exception:
                logger.exception("Backpack state change handler failed")

    def _notify(self, message: str) -> None:
        try:
            self._rhapi.ui.message_notify(self._rhapi.language.__(message))
        except Exception:
            logger.exception("Failed to emit UI message")

    #
    # socket.io handlers
    #

    def on_hello(self, data: Optional[dict] = None) -> None:
        """
        A browser reports that it opened a serial port to a backpack
        """
        data = data or {}
        client_id = str(data.get("id") or "")

        # a hello right after a bye is a page navigation, not a new
        # transmitter -- greet only clients not seen for a while
        seen = self._last_seen.get(client_id)
        fresh = seen is None or monotonic() - seen > 30

        client = self._touch(client_id, str(data.get("label") or "browser"))
        if client is None:
            return

        # anything queued before this browser showed up is stale
        self._drain()

        logger.info("Browser transmitter ready: %s", client.label)
        if fresh:
            self._notify(f"ELRS backpack connected via browser: {client.label}")
        self.broadcast_state()
        self._changed()

    def on_bye(self, data: Optional[dict] = None) -> None:
        """
        A browser reports that its serial port is closed. Kept quiet: on
        every page navigation the browser says bye and hello within a
        second, and a banner for each would be pure noise. A transmitter
        that is genuinely gone is announced by the watchdog instead.
        """
        data = data or {}
        client = self._clients.pop(str(data.get("id") or ""), None)
        if client is not None:
            logger.info("Browser transmitter released: %s", client.label)

        if not self.connected:
            self._drain()
        self.broadcast_state()
        self._changed()

    def on_ping(self, data: Optional[dict] = None) -> None:
        """
        Liveness ping from a browser holding an open port
        """
        data = data or {}
        client = self._touch(data.get("id"), str(data.get("label") or ""))
        if client is None:
            return
        if "rx_bytes" in data:
            client.rx_bytes = int(data.get("rx_bytes") or 0)
        if "tx_bytes" in data:
            client.tx_bytes = int(data.get("tx_bytes") or 0)

    def on_rx(self, data: Optional[dict] = None) -> None:
        """
        Bytes a browser read from its backpack
        """
        data = data or {}
        client = self._touch(data.get("id"))
        encoded = data.get("d")
        if not encoded:
            return

        try:
            raw = base64.b64decode(encoded)
        except Exception:
            logger.warning("Discarding malformed backpack data from browser")
            return

        if client is not None:
            client.rx_bytes += len(raw)
        self._parse_queue.put(raw)

    def set_client_version(self, version: str) -> None:
        """
        Records the backpack firmware version reported over the link
        """
        for client in self._clients.values():
            client.version = version

    #
    # State reporting
    #

    def state(self) -> dict:
        now = monotonic()
        clients = self._live_clients()
        state = {
            "enabled": self._enabled,
            "connected": bool(clients),
            "clients": [client.as_dict(now) for client in clients],
            "tx_packets": self._tx_packets,
            "tx_bytes": self._tx_bytes,
        }

        if self.extra_state is not None:
            try:
                state.update(self.extra_state())
            except Exception:
                logger.exception("Backpack extra state provider failed")

        return state

    def broadcast_state(self) -> None:
        """
        Pushes a link snapshot to every open RotorHazard page
        """
        try:
            self._rhapi.ui.socket_broadcast(EV_STATE, self.state())
        except Exception:
            logger.exception("Failed to broadcast backpack state")


class SerialTransport:
    """
    The classic transport: a backpack plugged into the machine running
    RotorHazard, reached over a serial port.
    """

    #: ports that are never a backpack on a Raspberry Pi / Windows host
    AVOIDED_PORTS = {"/dev/ttyAMA0", "/dev/ttyAMA10", "COM1"}

    def __init__(
        self,
        rhapi,
        receive_queue: Queue,
        on_state_change: Optional[Callable[[], None]] = None,
    ) -> None:
        self._rhapi = rhapi
        self._receive_queue = receive_queue
        self._on_state_change = on_state_change

        self._send_queue: Queue = Queue()
        self._parse_queue: Queue = Queue()
        self._connection = None
        self._connected = False
        self._greenlets: List[gevent.Greenlet] = []
        self._port_name = ""

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def enabled(self) -> bool:
        return self._connected

    def describe(self) -> str:
        return self._port_name or "no server serial port"

    def submit(self, packet: MSPPacket) -> None:
        if self._connected:
            self._send_queue.put(packet)

    def start(self, port_hint: str = "") -> bool:
        """
        Finds and opens the backpack.

        Every candidate port is probed with a version request; the first one
        that answers is the backpack.

        :param port_hint: A specific port to try first, e.g. ``/dev/ttyUSB0``
        :return: Whether a backpack was found
        """
        try:
            import serial
            import serial.tools.list_ports
        except ImportError:
            logger.error("pyserial is not available; cannot use the server serial port")
            return False

        from .msp import MSPPacketType, MSPTypes, build_packet

        probe = build_packet(MSPTypes.MSP_ELRS_GET_BACKPACK_VERSION)

        candidates = [
            port.device
            for port in serial.tools.list_ports.comports()
            if port.device not in self.AVOIDED_PORTS
        ]
        if port_hint:
            candidates = [port_hint] + [p for p in candidates if p != port_hint]

        for port in candidates:
            try:
                connection = serial.Serial(
                    port=port,
                    baudrate=BAUD_RATE,
                    bytesize=8,
                    parity="N",
                    stopbits=1,
                    timeout=5,
                    xonxoff=0,
                    rtscts=0,
                    write_timeout=5,
                )
            except Exception:
                logger.debug("Could not open %s; trying the next port", port)
                continue

            # some devkits reset when the port opens and need a moment
            gevent.sleep(2)
            connection.read_all()

            try:
                connection.write(probe.get_packet())
            except Exception:
                logger.debug("Could not write to %s; trying the next port", port)
                connection.close()
                continue

            gevent.sleep(0.2)

            answered = False
            for packet in MSPPacket.packets_from_bytes(connection.read_all()):
                if (
                    packet.type_ == MSPPacketType.RESPONSE
                    and packet.function == MSPTypes.MSP_ELRS_GET_BACKPACK_VERSION
                ):
                    answered = True
                    break

            if answered:
                self._connection = connection
                self._connected = True
                self._port_name = port
                break

            connection.close()
        else:
            return False

        self._greenlets = [
            gevent.spawn(self._sender),
            gevent.spawn(self._receiver),
            gevent.spawn(self._parser),
        ]
        logger.info("Backpack found on the server's serial port %s", self._port_name)
        if self._on_state_change is not None:
            self._on_state_change()
        return True

    def stop(self) -> None:
        self._connected = False

        for greenlet in self._greenlets:
            greenlet.kill(block=False)
        self._greenlets = []

        if self._connection is not None:
            try:
                self._connection.close()
            except Exception:
                pass
            self._connection = None

        self._port_name = ""
        if self._on_state_change is not None:
            self._on_state_change()

    def _device_lost(self) -> None:
        """
        The port vanished mid-use -- a pulled USB plug, not a fault
        """
        if not self._connected:
            return
        self._connected = False

        logger.info(
            "Serial backpack on %s disconnected (device removed)",
            self._port_name,
        )
        try:
            self._rhapi.ui.message_notify(
                self._rhapi.language.__(
                    f"ELRS backpack on {self._port_name} disconnected"
                )
            )
        except Exception:
            logger.exception("Failed to emit UI message")

    def _sender(self) -> None:
        try:
            while self._connected:
                packet: MSPPacket = self._send_queue.get()
                try:
                    self._connection.write(packet.get_packet())
                except OSError:  # pyserial's SerialException is an OSError
                    self._device_lost()
                    break
        except Exception:
            logger.exception("Serial backpack write failed")
        finally:
            self.stop()

    def _receiver(self) -> None:
        try:
            while self._connected:
                try:
                    data = self._connection.read_all()
                except OSError:  # pyserial's SerialException is an OSError
                    self._device_lost()
                    break
                if data:
                    self._parse_queue.put(data)
                gevent.sleep(0.05)
        except Exception:
            logger.exception("Serial backpack read failed")
        finally:
            self.stop()

    def _parser(self) -> None:
        def chunks():
            while True:
                yield self._parse_queue.get()

        for packet in MSPPacket.packets_from_chunks(chunks()):
            try:
                self._receive_queue.put_nowait(packet)
            except gevent.queue.Full:
                logger.warning("Backpack receive queue full; packet dropped")


@dataclass
class TransportHub:
    """
    Fans every outgoing packet out to all active transports.

    With both transports enabled the same OSD data leaves two radios at
    once -- the operator's PC and the timer -- which is simply better
    coverage of the field.
    """

    transports: List[object] = field(default_factory=list)

    def add(self, transport) -> None:
        if transport not in self.transports:
            self.transports.append(transport)

    def remove(self, transport) -> None:
        if transport in self.transports:
            self.transports.remove(transport)

    @property
    def connected(self) -> bool:
        return any(transport.connected for transport in self.transports)

    def describe(self) -> str:
        parts = [
            transport.describe()
            for transport in self.transports
            if transport.connected
        ]
        return ", ".join(parts) if parts else "not connected"

    def send(self, packet: MSPPacket) -> None:
        for transport in self.transports:
            transport.submit(packet)
