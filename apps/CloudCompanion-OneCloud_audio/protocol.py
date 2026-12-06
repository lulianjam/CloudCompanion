"""CloudCompanion 1.9.1 payloads, derived from Android CarActivity."""
from functools import reduce
from operator import xor

MAGIC = bytes.fromhex("01 55 92")
DIRECTIONS = {
    "stop": (0, 0),
    "forward": (1, 1),
    "reverse": (2, 2),
    "left": (2, 1),
    "right": (1, 2),
}
PERIOD = 0.2


def checksum(data):
    return reduce(xor, data, 0)


def make_frame(kind, *payload):
    body = bytes((9, kind, *payload))
    return MAGIC + body + bytes((checksum(body),))


def motion(direction, camera=0, light=0):
    left, right = DIRECTIONS[direction]
    return make_frame(1, left, camera, right, 0, light)


def speed(left, right):
    if not all(isinstance(value, int) and 0 <= value <= 100 for value in (left, right)):
        raise ValueError("wheel settings must be integers from 0 to 100")
    return make_frame(3, left, right, left // 2, right // 2, 1)


class FrameBuffer:
    """Recover known messages from a single TCP direction."""

    def __init__(self, incoming):
        self._buffer = bytearray()
        self._length_byte = 7 if incoming else 9

    def feed(self, chunk):
        self._buffer.extend(chunk)
        frames = []
        wire_header = MAGIC + bytes((self._length_byte,))
        size = self._length_byte + 2
        while True:
            start = self._buffer.find(wire_header)
            if start < 0:
                # Keep a partial header across reads.
                del self._buffer[: max(0, len(self._buffer) - len(wire_header) + 1)]
                return frames
            del self._buffer[:start]
            if len(self._buffer) < size:
                return frames
            frame = bytes(self._buffer[:size])
            if frame[4] not in (1, 3) or (size == 11 and checksum(frame[3:-1]) != frame[-1]):
                del self._buffer[0]
                continue
            frames.append(frame)
            del self._buffer[:size]


def decode(frame):
    fields = {"hex": frame.hex(" ").upper(), "length": len(frame)}
    if len(frame) == 11 and frame[4] == 1:
        fields.update(kind="motion", left=frame[5], right=frame[7],
                      camera=frame[6], offset8=frame[8], light=frame[9])
    elif len(frame) == 11:
        fields.update(kind="speed", left=frame[5], right=frame[6],
                      left_half=frame[7], right_half=frame[8], flag=frame[9])
    elif frame[4] == 1:
        battery = int.from_bytes(frame[5:6], byteorder="big", signed=True)
        fields.update(kind="battery", battery=battery, charging=frame[6] == 1,
                      unknown_tail=frame[7:].hex(" "))
    elif frame[5] == 1:
        fields.update(kind="speed_ack", success=frame[6] == 1, status=frame[6],
                      unknown_tail=frame[7:].hex(" "))
    else:
        fields.update(kind="unknown_response")
    return fields
