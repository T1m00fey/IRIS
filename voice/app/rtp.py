import asyncio
import random
import struct


AST_RATE = 8000
FRAME_MS = 20
FRAME_SAMPLES = AST_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES
RTP_HEADER_SIZE = 12
ALAW_PAYLOAD_TYPE = 8


def parse_rtp(packet):
    if len(packet) < RTP_HEADER_SIZE:
        return None

    if packet[0] >> 6 != 2:
        return None

    offset = 12 + (packet[0] & 0x0F) * 4

    if len(packet) < offset:
        return None

    if packet[0] & 0x10:
        if len(packet) < offset + 4:
            return None

        extension_size = struct.unpack_from(
            "!H", packet, offset + 2
        )[0]

        offset += 4 + extension_size * 4

    if offset > len(packet):
        return None

    end = len(packet)

    if packet[0] & 0x20:
        padding = packet[-1]

        if padding == 0 or padding > end - offset:
            return None

        end -= padding

    payload_type = packet[1] & 0x7F
    payload = packet[offset:end]

    return payload_type, payload


class RtpSender:

    def __init__(self):
        self.sequence = random.randint(0, 65535)
        self.timestamp = random.randint(0, 0xFFFFFFFF)
        self.ssrc = random.randint(0, 0xFFFFFFFF)
        self.first = True

    def packet(self, payload):

        second_byte = ALAW_PAYLOAD_TYPE

        if self.first:
            second_byte |= 0x80
            self.first = False

        header = struct.pack(
            "!BBHII",
            0x80,
            second_byte,
            self.sequence,
            self.timestamp,
            self.ssrc
        )

        self.sequence = (self.sequence + 1) & 0xFFFF
        self.timestamp = (
            self.timestamp + FRAME_SAMPLES
        ) & 0xFFFFFFFF

        return header + payload


class RtpProtocol(asyncio.DatagramProtocol):

    def __init__(self):
        self.queue = asyncio.Queue(maxsize=50)

    def datagram_received(self, data, addr):
        try:
            self.queue.put_nowait(data)
        except asyncio.QueueFull:
            self.queue.get_nowait()
            self.queue.put_nowait(data)
