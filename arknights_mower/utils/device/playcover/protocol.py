"""PlayTools wire protocol: frame encoding and decoding without any I/O.

The injected PlayTools framework speaks a tiny length-prefixed request protocol
over TCP. This module owns the byte layout only, so the framing can be
verified against synthetic buffers without a device attached.

Request layout (client to service): a 2-byte command length followed by that
many ASCII command bytes. The value is the count of bytes that follow, not the
total frame size.

Response layout differs per command and is documented on each decoder.
"""

import math
import struct
from collections.abc import Iterator
from dataclasses import dataclass

HANDSHAKE_REQUEST = b"MAA\x00"
HANDSHAKE_RESPONSE = b"OKAY"

#: Lowest protocol version this client accepts. Version 2 is the floor the
#: reference client requires; version 3 adds the BGR and ScreenCaptureKit
#: screencap variants, which are not used here.
MIN_PROTOCOL_VERSION = 2

COMMAND_VERN = b"VERN"
COMMAND_SIZE = b"SIZE"
COMMAND_SCRN = b"SCRN"
COMMAND_TUCH = b"TUCH"
COMMAND_TERM = b"TERM"

#: Longest distance, in screen pixels, a single move payload may cover. A hop
#: longer than this is split so the game receives a stream of move events
#: instead of one teleport from press to release.
MAX_TOUCH_STEP = 32

_UINT32 = struct.Struct(">I")
_UINT16 = struct.Struct(">H")


class ProtocolError(Exception):
    """The peer violated the wire format."""


class ShortRead(ProtocolError):
    """The service closed or stalled before a complete frame arrived."""


class VersionRejected(ProtocolError):
    """The service speaks a protocol version this client cannot drive."""

    def __init__(self, version: int, minimum: int = MIN_PROTOCOL_VERSION):
        super().__init__(f"PlayTools 协议版本 {version} 低于最低要求的 {minimum}")
        self.version = version
        self.minimum = minimum


class TouchPhase:
    BEGAN = 0
    MOVED = 1
    ENDED = 3


def encode_request(command: bytes) -> bytes:
    """Frame one command as the service expects it."""
    if not command:
        raise ValueError("命令不能为空")
    if len(command) > 0xFFFF:
        raise ValueError("命令超过 16 位长度上限")
    return _UINT16.pack(len(command)) + command


def decode_handshake(data: bytes) -> None:
    if data != HANDSHAKE_RESPONSE:
        raise ProtocolError(f"握手应答无效：{data!r}")


def decode_version(data: bytes) -> int:
    """Return the protocol version carried by a big-endian uint32."""
    if len(data) != 4:
        raise ShortRead(f"版本应答需要 4 字节，实际收到 {len(data)} 字节")
    version = _UINT32.unpack(data)[0]
    if version < MIN_PROTOCOL_VERSION:
        raise VersionRejected(version)
    return version


def decode_size(data: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` from two big-endian uint16 values."""
    if len(data) != 4:
        raise ShortRead(f"尺寸应答需要 4 字节，实际收到 {len(data)} 字节")
    width, height = struct.unpack(">HH", data)
    if width == 0 or height == 0:
        raise ProtocolError(f"尺寸应答无效：{width}×{height}")
    return width, height


def decode_screencap_length(data: bytes) -> int:
    """Return the byte length announced by a screencap header."""
    if len(data) != 4:
        raise ShortRead(f"截图长度头需要 4 字节，实际收到 {len(data)} 字节")
    length = _UINT32.unpack(data)[0]
    if length == 0:
        raise ProtocolError("截图长度为零")
    return length


def expected_screencap_length(width: int, height: int) -> int:
    """RGBA frame size for a screen of this size."""
    return width * height * 4


def check_screencap_length(length: int, width: int, height: int) -> None:
    """Reject a frame whose announced size contradicts the reported screen.

    The reference client only warns here and then resizes the buffer, which
    leaves the decoder reading a mismatched image. Treating it as an error
    keeps a shifted stream from being interpreted as a valid frame.
    """
    expected = expected_screencap_length(width, height)
    if length != expected:
        raise ProtocolError(
            f"截图长度 {length} 与屏幕 {width}×{height} 的 RGBA 长度 {expected} 不符"
        )


def encode_touch(phase: int, x: int, y: int, contact: int = 0) -> bytes:
    """Frame one touch payload: phase, x, y as big-endian uint16, contact.

    Coordinates outside the uint16 range are clamped rather than wrapped, so a
    rounding slip at the screen edge presses the edge instead of the far side.
    """
    if phase not in (TouchPhase.BEGAN, TouchPhase.MOVED, TouchPhase.ENDED):
        raise ValueError(f"未知触控阶段：{phase}")
    if not 0 <= contact <= 0xFF:
        raise ValueError(f"contact 超出单字节范围：{contact}")
    return (
        bytes([phase])
        + _UINT16.pack(_clamp_axis(x))
        + _UINT16.pack(_clamp_axis(y))
        + bytes([contact])
    )


def _clamp_axis(value: int) -> int:
    if value < 0:
        return 0
    if value > 0xFFFF:
        return 0xFFFF
    return int(value)


def iter_touch_points(
    points: list[tuple[int, int]], contact: int = 0
) -> Iterator[bytes]:
    """Yield the touch payloads for a gesture: one began, moves, one ended.

    Consecutive duplicate points are collapsed, and the final point is
    delivered by the release rather than by a move that repeats it. The
    release therefore always names where the finger left the screen.

    Long hops are subdivided so every gesture that actually travels carries
    move payloads. A caller that hands over just the two endpoints would
    otherwise emit a press and a release at different places with nothing in
    between, which the game reads as a tap: scrolling never moves.
    """
    if not points:
        raise ValueError("手势至少需要一个点")
    unique: list[tuple[int, int]] = []
    for point in points:
        if not unique or unique[-1] != point:
            unique.append(point)
    unique = _subdivide(unique)
    first = unique[0]
    yield encode_touch(TouchPhase.BEGAN, first[0], first[1], contact)
    for point in unique[1:-1]:
        yield encode_touch(TouchPhase.MOVED, point[0], point[1], contact)
    last = unique[-1]
    yield encode_touch(TouchPhase.ENDED, last[0], last[1], contact)


def subdivide_path(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Public alias of :func:`_subdivide` for callers pacing a gesture per hop."""
    return _subdivide(points)


def _subdivide(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Insert points so no step exceeds :data:`MAX_TOUCH_STEP` pixels."""
    if len(points) < 2:
        return points
    dense = [points[0]]
    for previous, current in zip(points, points[1:]):
        span = math.hypot(current[0] - previous[0], current[1] - previous[1])
        steps = int(span // MAX_TOUCH_STEP)
        for index in range(1, steps + 1):
            ratio = index / (steps + 1)
            dense.append(
                (
                    int(round(previous[0] + (current[0] - previous[0]) * ratio)),
                    int(round(previous[1] + (current[1] - previous[1]) * ratio)),
                )
            )
        if dense[-1] != current:
            dense.append(current)
    return dense


@dataclass(frozen=True)
class ScreenSize:
    width: int
    height: int

    @property
    def rgba_bytes(self) -> int:
        return expected_screencap_length(self.width, self.height)
