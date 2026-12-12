"""PlayTools client: one connection, one command at a time, with budgets.

The service accepts a single TCP connection and answers immediately, so the
client is deliberately synchronous and holds no queue. Every read runs under
the caller's deadline; a failure during a frame closes the socket so the next
call re-handshakes rather than continuing mid-frame.

This module owns socket state only. Framing lives in ``protocol`` and pixel
conversion lives in ``geometry``.
"""

import socket
import time
from contextlib import contextmanager

import numpy as np

from arknights_mower.utils.device.playcover.protocol import (
    COMMAND_SCRN,
    COMMAND_SIZE,
    COMMAND_TERM,
    COMMAND_TUCH,
    COMMAND_VERN,
    HANDSHAKE_REQUEST,
    HANDSHAKE_RESPONSE,
    ProtocolError,
    ShortRead,
    TouchPhase,
    VersionRejected,
    check_screencap_length,
    decode_handshake,
    decode_screencap_length,
    decode_size,
    decode_version,
    encode_request,
    encode_touch,
    iter_touch_points,
    subdivide_path,
)

DEFAULT_HANDSHAKE_TIMEOUT = 1.5
DEFAULT_IO_TIMEOUT = 5.0
DEFAULT_TOUCH_TIMEOUT = 2.0
#: Pause between the down and up of a tap. iOS rejects a zero-length press in
#: some UIs, which reads as a missed tap rather than a fast one.
TAP_HOLD_SECONDS = 0.05


class PlayToolsError(Exception):
    """The service could not be reached or violated the protocol."""


class PlayToolsTimeout(PlayToolsError):
    """An operation exceeded its deadline."""


class PlayToolsConnection:
    """Drive one PlayTools service endpoint.

    ``connect`` performs the handshake, version check and size query, so a
    successful call guarantees the client can produce frames.
    """

    def __init__(
        self,
        address: str,
        *,
        handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
        io_timeout: float = DEFAULT_IO_TIMEOUT,
        touch_timeout: float = DEFAULT_TOUCH_TIMEOUT,
    ) -> None:
        self.address = address
        self.handshake_timeout = handshake_timeout
        self.io_timeout = io_timeout
        self.touch_timeout = touch_timeout
        self._socket: socket.socket | None = None
        self._size: tuple[int, int] | None = None
        self._version: int | None = None

    # -- lifecycle ---------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._socket is not None and self._size is not None

    @property
    def size(self) -> tuple[int, int]:
        if self._size is None:
            raise PlayToolsError("尚未连接，尺寸未知")
        return self._size

    @property
    def version(self) -> int | None:
        return self._version

    def connect(self) -> None:
        """Handshake, check the version, then read the screen size."""
        if self.connected:
            return
        self.close()
        host, port = _split_address(self.address)
        try:
            sock = socket.create_connection(
                (host, port), timeout=self.handshake_timeout
            )
        except OSError as exc:
            raise PlayToolsError(f"无法连接 {self.address}：{exc}") from exc
        try:
            sock.settimeout(self.handshake_timeout)
            sock.sendall(HANDSHAKE_REQUEST)
            decode_handshake(self._read_exact(sock, 4))
            sock.settimeout(self.io_timeout)
            self._version = decode_version(self._round_trip(sock, COMMAND_VERN, 4))
            self._size = decode_size(self._round_trip(sock, COMMAND_SIZE, 4))
        except BaseException:
            _close_quietly(sock)
            self._size = None
            raise
        self._socket = sock

    def close(self) -> None:
        sock, self._socket = self._socket, None
        self._size = None
        if sock is not None:
            _close_quietly(sock)

    # -- operations --------------------------------------------------------

    def screencap(self) -> np.ndarray:
        """Return one RGBA frame as an ``(h, w, 4)`` uint8 array."""
        if not self.connected:
            self.connect()
        sock = self._require_socket()
        width, height = self.size
        try:
            sock.settimeout(self.io_timeout)
            sock.sendall(encode_request(COMMAND_SCRN))
            length = decode_screencap_length(self._read_exact(sock, 4))
            check_screencap_length(length, width, height)
            raw = self._read_exact(sock, length)
        except BaseException:
            # A partial frame leaves the stream unusable until the next
            # handshake, so the connection is dropped rather than resumed.
            self.close()
            raise
        return np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 4))

    def tap(self, point: tuple[int, int], *, hold: float = TAP_HOLD_SECONDS) -> None:
        x, y = point
        self._send_touch(encode_touch(0, x, y, 0))
        if hold > 0:
            time.sleep(hold)
        self._send_touch(encode_touch(3, x, y, 0))

    def swipe(
        self,
        points: list[tuple[int, int]],
        *,
        duration: float = 0.5,
        interval: float = 0.01,
    ) -> None:
        """Replay a gesture, releasing the contact even if a move fails.

        The path is paced uniformly across ``duration``. The final point is
        delivered by the release itself, so no separate move repeats it.
        """
        if not points:
            raise ValueError("手势至少需要一个点")
        payloads = list(iter_touch_points(points))
        # Drop the last move: the ended payload already carries that position.
        moves = payloads[1:-1]
        step = max(duration, 0) / (len(moves) + 1)
        try:
            self._send_touch(payloads[0])
            if step > 0:
                time.sleep(step)
            for payload in moves:
                self._send_touch(payload)
                if step > 0:
                    time.sleep(step)
        finally:
            # A held finger blocks every later input, so release regardless.
            self._send_touch(payloads[-1])

    def motion(self, phase: int, point: tuple[int, int]) -> None:
        """Send one touch phase on its own, without pacing.

        Unlike ``swipe`` this starts no gesture of its own: BEGAN leaves the
        contact held down until a later call delivers ENDED, mirroring the
        Android behaviour where the pressed state survives between separate
        ``input motionevent`` commands. The caller owns the timing.
        """
        x, y = point
        self._send_touch(encode_touch(phase, x, y, 0))

    #: 抬手前在原位补发静止 MOVED 的总时长。iOS 的滚动速度按最近几个触控事件
    #: 估算：只放慢尾段仍留有几百 px/s 的抬手速度，足以触发惯性漂移数秒；同点
    #: 静止事件会把速度估计压到零，抬手后画面即刻停稳。
    SETTLE_MS = 180.0
    SETTLE_HOLDS = 3

    def swipe_timed(
        self,
        points: list[tuple[int, int]],
        durations_ms: list[float],
        *,
        settle_ms: float | None = None,
    ) -> None:
        """Replay a gesture with one duration budget per waypoint segment.

        ``swipe`` paces the whole path uniformly, which turns a deliberately
        slow-ended ``no-inertia`` drag into a constant-speed flick: iOS scroll
        views keep coasting after release and the screen never settles. Here
        each segment's hops share only that segment's time, and before the
        release the finger holds still at the endpoint for ``settle_ms`` so
        the velocity estimate decays to zero. As with ``swipe``, the release
        is sent even when a mid-path send fails.
        """
        if len(points) < 2:
            raise ValueError("手势至少需要两个路径点")
        if len(durations_ms) != len(points) - 1:
            raise ValueError("分段时长数量必须比路径点少一")
        if settle_ms is None:
            settle_ms = self.SETTLE_MS
        legs = []
        for start, end, ms in zip(points, points[1:], durations_ms):
            hops = subdivide_path([tuple(start), tuple(end)])[1:]
            budget = max(float(ms), 0.0) / 1000.0
            legs.append((hops, budget))
        last = points[-1]
        try:
            first = points[0]
            self._send_touch(encode_touch(TouchPhase.BEGAN, first[0], first[1], 0))
            for index, (hops, budget) in enumerate(legs):
                last_leg = index == len(legs) - 1
                # The release payload carries the final position, so the last
                # hop of the final leg is not sent as a separate move.
                moves = hops[:-1] if last_leg and hops else hops
                step = budget / max(len(moves), 1)
                for x, y in moves:
                    self._send_touch(encode_touch(TouchPhase.MOVED, x, y, 0))
                    if step > 0:
                        time.sleep(step)
                if not moves and last_leg and budget > 0:
                    time.sleep(budget)
            if settle_ms and settle_ms > 0:
                hold = float(settle_ms) / 1000.0 / self.SETTLE_HOLDS
                for _ in range(self.SETTLE_HOLDS):
                    self._send_touch(
                        encode_touch(TouchPhase.MOVED, last[0], last[1], 0)
                    )
                    if hold > 0:
                        time.sleep(hold)
        finally:
            self._send_touch(encode_touch(TouchPhase.ENDED, last[0], last[1], 0))

    def terminate(self) -> None:
        """Ask the service to stop the game; the connection is left open.

        The reference service sends no acknowledgement for this command, so
        success means the request was written, not that the app exited.
        """
        if not self.connected:
            return
        sock = self._require_socket()
        sock.settimeout(self.io_timeout)
        sock.sendall(encode_request(COMMAND_TERM))

    # -- internals ---------------------------------------------------------

    def _send_touch(self, payload: bytes) -> None:
        if not self.connected:
            self.connect()
        sock = self._require_socket()
        try:
            sock.settimeout(self.touch_timeout)
            # The length prefix must cover the magic and the coordinates: the
            # service reads exactly that many bytes and then indexes them as
            # phase/x/y/contact, so a short frame is an out-of-range read.
            sock.sendall(encode_request(COMMAND_TUCH + payload))
        except OSError as exc:
            self.close()
            raise PlayToolsTimeout(f"触控发送失败：{exc}") from exc

    def _require_socket(self) -> socket.socket:
        if self._socket is None:
            raise PlayToolsError("连接已关闭")
        return self._socket

    def _round_trip(
        self, sock: socket.socket, command: bytes, response_length: int
    ) -> bytes:
        sock.sendall(encode_request(command))
        return self._read_exact(sock, response_length)

    @staticmethod
    def _read_exact(sock: socket.socket, length: int) -> bytes:
        buffer = bytearray()
        while len(buffer) < length:
            try:
                chunk = sock.recv(length - len(buffer))
            except socket.timeout as exc:
                raise PlayToolsTimeout(
                    f"读取 {length} 字节超时，已收到 {len(buffer)} 字节"
                ) from exc
            except OSError as exc:
                raise PlayToolsError(f"读取失败：{exc}") from exc
            if not chunk:
                raise ShortRead(
                    f"连接提前关闭，期望 {length} 字节，收到 {len(buffer)} 字节"
                )
            buffer.extend(chunk)
        return bytes(buffer)


def _split_address(address: str) -> tuple[str, int]:
    host, separator, port = address.rpartition(":")
    if not separator or not host or not port:
        raise PlayToolsError(f"地址格式应为 host:port，实际为 {address!r}")
    try:
        return host, int(port)
    except ValueError as exc:
        raise PlayToolsError(f"端口不是整数：{port!r}") from exc


def _close_quietly(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass


@contextmanager
def open_connection(address: str, **kwargs):
    """Connect for the duration of the block, closing even on failure."""
    connection = PlayToolsConnection(address, **kwargs)
    connection.connect()
    try:
        yield connection
    finally:
        connection.close()


__all__ = [
    "PlayToolsConnection",
    "PlayToolsError",
    "PlayToolsTimeout",
    "ProtocolError",
    "ShortRead",
    "VersionRejected",
    "HANDSHAKE_RESPONSE",
    "open_connection",
]
