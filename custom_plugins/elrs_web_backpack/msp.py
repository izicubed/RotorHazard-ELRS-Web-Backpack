"""
MSP v2 framing for the ExpressLRS Backpack.

Derived from the VRxC_ELRS plugin by Bryce "GRUBBY" Gruber
(https://github.com/i-am-grub/VRxC_ELRS), GPL-3.0. Changes here:

* the byte-stream parser keeps its state across chunk boundaries, so a
  packet split between two reads is no longer dropped -- essential when
  the bytes arrive from a browser in arbitrarily sized pieces;
* unknown MSP function ids no longer raise out of the parser;
* no ``typing_extensions`` dependency.
"""

import logging
from collections.abc import Generator, Iterable, Sequence
from enum import Enum, IntEnum, auto
from typing import Optional, Union

logger = logging.getLogger(__name__)

MSP_HEADER_LENGTH = 8


class MSPState(Enum):
    IDLE = auto()
    HEADER_START = auto()
    HEADER_X = auto()
    HEADER_V2_NATIVE = auto()
    PAYLOAD_V2_NATIVE = auto()
    CHECKSUM_V2_NATIVE = auto()


class MSPPacketType(IntEnum):
    UNKNOWN = ord("!")
    COMMAND = ord("<")
    RESPONSE = ord(">")


class MSPTypes(IntEnum):
    """
    ExpressLRS Backpack MSP function ids
    """

    MSP_ELRS_FUNC = 0x4578  # ['E','x']

    MSP_SET_RX_CONFIG = 45
    MSP_VTX_CONFIG = 88
    MSP_SET_VTX_CONFIG = 89
    MSP_EEPROM_WRITE = 250

    # ELRS specific opcodes
    MSP_ELRS_RF_MODE = 0x06
    MSP_ELRS_TX_PWR = 0x07
    MSP_ELRS_TLM_RATE = 0x08
    MSP_ELRS_BIND = 0x09
    MSP_ELRS_MODEL_ID = 0x0A
    MSP_ELRS_REQU_VTX_PKT = 0x0B
    MSP_ELRS_SET_TX_BACKPACK_WIFI_MODE = 0x0C
    MSP_ELRS_SET_VRX_BACKPACK_WIFI_MODE = 0x0D
    MSP_ELRS_SET_RX_WIFI_MODE = 0x0E
    MSP_ELRS_SET_RX_LOAN_MODE = 0x0F
    MSP_ELRS_GET_BACKPACK_VERSION = 0x10
    MSP_ELRS_BACKPACK_CRSF_TLM = 0x11
    MSP_ELRS_SET_SEND_UID = 0x00B5
    MSP_ELRS_SET_OSD = 0x00B6

    # outgoing: from the backpack, or forwarded from the TX backpack to the VRx
    MSP_ELRS_BACKPACK_GET_CHANNEL_INDEX = 0x0300
    MSP_ELRS_BACKPACK_SET_CHANNEL_INDEX = 0x0301
    MSP_ELRS_BACKPACK_GET_FREQUENCY = 0x0302
    MSP_ELRS_BACKPACK_SET_FREQUENCY = 0x0303
    MSP_ELRS_BACKPACK_GET_RECORDING_STATE = 0x0304
    MSP_ELRS_BACKPACK_SET_RECORDING_STATE = 0x0305
    MSP_ELRS_BACKPACK_GET_VRX_MODE = 0x0306
    MSP_ELRS_BACKPACK_SET_VRX_MODE = 0x0307
    MSP_ELRS_BACKPACK_GET_RSSI = 0x0308
    MSP_ELRS_BACKPACK_GET_BATTERY_VOLTAGE = 0x0309
    MSP_ELRS_BACKPACK_GET_FIRMWARE = 0x030A
    MSP_ELRS_BACKPACK_SET_BUZZER = 0x030B
    MSP_ELRS_BACKPACK_SET_OSD_ELEMENT = 0x030C
    MSP_ELRS_BACKPACK_SET_HEAD_TRACKING = 0x030D
    MSP_ELRS_BACKPACK_SET_RTC = 0x030E

    # incoming: originating from the VRx
    MSP_ELRS_BACKPACK_SET_MODE = 0x0380
    MSP_ELRS_BACKPACK_GET_VERSION = 0x0381
    MSP_ELRS_BACKPACK_GET_STATUS = 0x0382
    MSP_ELRS_BACKPACK_SET_PTR = 0x0383


class MSPPacket:
    """
    A single MSP v2 packet
    """

    def __init__(self) -> None:
        self._type: MSPPacketType = MSPPacketType.COMMAND
        self._function: Optional[MSPTypes] = None
        self._payload: bytes = b""
        self._flags: int = 0

    #
    # Parsing
    #

    @classmethod
    def packets_from_bytes(cls, data: Iterable[int]) -> Generator["MSPPacket", None, None]:
        """
        Parses every complete packet found in a block of bytes

        :param data: The bytes to parse
        :yield: The parsed packets
        """
        yield from cls._generate_packets(iter(data))

    @classmethod
    def packets_from_chunks(
        cls, chunks: Iterable[bytes]
    ) -> Generator["MSPPacket", None, None]:
        """
        Parses packets from a stream of byte chunks. The parser state is
        carried across chunk boundaries, so packets may be split anywhere.

        :param chunks: An iterable yielding blocks of bytes
        :yield: The parsed packets
        """

        def _bytes() -> Generator[int, None, None]:
            for chunk in chunks:
                if chunk is None:
                    return
                yield from chunk

        yield from cls._generate_packets(_bytes())

    @classmethod
    def _generate_packets(
        cls, data: Iterable[int]
    ) -> Generator["MSPPacket", None, None]:
        """
        Runs the MSP v2 state machine over a byte generator

        :param data: The byte generator
        :yield: The generated packets
        """
        state = MSPState.IDLE
        type_ = MSPPacketType.UNKNOWN
        flags = 0
        function_: Optional[MSPTypes] = None
        buffer = bytearray()
        length = 0
        crc = 0

        for c in data:

            if state == MSPState.IDLE:
                if c == ord("$"):
                    buffer = bytearray()
                    buffer.append(c)
                    state = MSPState.HEADER_START

            elif state == MSPState.HEADER_START:
                if c == ord("X"):
                    buffer.append(c)
                    state = MSPState.HEADER_X
                else:
                    state = MSPState.IDLE

            elif state == MSPState.HEADER_X:
                crc = 0

                if c in (MSPPacketType.COMMAND, MSPPacketType.RESPONSE):
                    buffer.append(c)
                    type_ = MSPPacketType(c)
                    state = MSPState.HEADER_V2_NATIVE
                else:
                    type_ = MSPPacketType.UNKNOWN
                    state = MSPState.IDLE

            elif state == MSPState.HEADER_V2_NATIVE:
                buffer.append(c)
                crc = cls._crc8_dvb_s2(crc, c)

                if len(buffer) == MSP_HEADER_LENGTH:
                    flags = buffer[3]
                    raw_function = cls._bytes_to_int(buffer[4:6])
                    length = cls._bytes_to_int(buffer[6:8])

                    try:
                        function_ = MSPTypes(raw_function)
                    except ValueError:
                        # not a function we know about: keep consuming the
                        # frame so the stream stays aligned, then drop it
                        function_ = None

                    state = (
                        MSPState.CHECKSUM_V2_NATIVE
                        if length == 0
                        else MSPState.PAYLOAD_V2_NATIVE
                    )

            elif state == MSPState.PAYLOAD_V2_NATIVE:
                buffer.append(c)
                crc = cls._crc8_dvb_s2(crc, c)

                if len(buffer) - MSP_HEADER_LENGTH == length:
                    state = MSPState.CHECKSUM_V2_NATIVE

            elif state == MSPState.CHECKSUM_V2_NATIVE:
                if c == crc and function_ is not None:
                    packet = cls()
                    packet.set_type(type_)
                    packet.set_flags(flags)
                    packet.set_function(function_)

                    if len(buffer) - MSP_HEADER_LENGTH > 0:
                        packet.set_payload(buffer[MSP_HEADER_LENGTH:])

                    yield packet

                state = MSPState.IDLE

            else:
                state = MSPState.IDLE

    #
    # Accessors
    #

    @property
    def function(self) -> Optional[MSPTypes]:
        """
        The packet's function id
        """
        return self._function

    @property
    def type_(self) -> MSPPacketType:
        """
        The packet's type
        """
        return self._type

    @property
    def payload(self) -> bytes:
        """
        The packet's payload
        """
        return self._payload

    def set_function(self, function: MSPTypes) -> None:
        """
        Sets the function for the packet

        :param function: The function id
        """
        self._function = function

    def set_payload(self, payload: Union[Sequence[int], bytes, bytearray]) -> None:
        """
        Sets the payload for the packet

        :param payload: The payload of the packet
        """
        self._payload = bytes(payload)

    def set_flags(self, flags: int) -> None:
        """
        Sets the flags for the packet

        :param flags: The flags of the packet
        """
        self._flags = flags

    def set_type(self, type_: MSPPacketType) -> None:
        """
        Sets the type for the packet

        :param type_: The type of the packet
        """
        self._type = type_

    def iterate_payload(self) -> Generator[int, None, None]:
        """
        Yields the data in the packet

        :yield: Payload values
        """
        yield from self._payload

    def get_payload_size(self) -> int:
        """
        The size of the payload

        :return: The number of payload bytes
        """
        return len(self._payload)

    #
    # Serialization
    #

    @staticmethod
    def _int_to_bytes(a: int) -> bytes:
        return a.to_bytes(2, "little")

    @staticmethod
    def _bytes_to_int(a: Union[bytes, bytearray]) -> int:
        return int.from_bytes(a, "little")

    def _payload_size(self) -> bytes:
        return self._int_to_bytes(self.get_payload_size())

    @staticmethod
    def _crc8_dvb_s2(crc: int, a: int) -> int:
        crc = crc ^ a
        for _ in range(8):
            if crc & 0x80:
                crc = (crc << 1) ^ 0xD5
            else:
                crc = crc << 1
        return crc & 0xFF

    @classmethod
    def _calculate_checksum(cls, body: Sequence[int]) -> int:
        crc = 0
        for x in body:
            crc = cls._crc8_dvb_s2(crc, x)
        return crc

    def _create_body(self) -> bytearray:
        assert self._function is not None

        body = bytearray()
        body.append(self._flags)
        body += self._int_to_bytes(self._function)
        body += self._payload_size()
        body += self._payload

        return body

    def get_packet(self) -> bytearray:
        """
        Get the constructed packet

        :return: The constructed packet
        """
        assert self._type is not MSPPacketType.UNKNOWN

        msp = bytearray()
        msp.append(ord("$"))
        msp.append(ord("X"))
        msp.append(self._type)

        body = self._create_body()
        msp += bytes(body)
        msp.append(self._calculate_checksum(body))

        return msp


def build_packet(
    function: MSPTypes,
    payload: Union[Sequence[int], bytes, bytearray] = b"",
    type_: MSPPacketType = MSPPacketType.COMMAND,
) -> MSPPacket:
    """
    Convenience constructor for an outgoing packet

    :param function: The function id
    :param payload: The payload, defaults to empty
    :param type_: The packet type, defaults to a command
    :return: The packet
    """
    packet = MSPPacket()
    packet.set_type(type_)
    packet.set_function(function)
    packet.set_payload(payload)
    return packet
