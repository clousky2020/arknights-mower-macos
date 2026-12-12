"""The PlayTools socket client is exercised against a loopback fake service.

The fake binds an ephemeral port on 127.0.0.1 and speaks the documented
frames, so the client's handshake, budgets, frame validation and release
behaviour are verified without PlayCover or a running game.
"""

import socket
import struct
import threading
import time

import numpy as np
import pytest

from arknights_mower.utils.device.playcover.client import (
    PlayToolsConnection,
    PlayToolsError,
    PlayToolsTimeout,
    open_connection,
)
from arknights_mower.utils.device.playcover.protocol import (
    HANDSHAKE_RESPONSE,
    ProtocolError,
    ShortRead,
    VersionRejected,
)

WIDTH = 8
HEIGHT = 6


class FakeService:
    """A minimal PlayTools service that records what the client sent."""

    def __init__(
        self,
        *,
        version: int = 3,
        size: tuple[int, int] = (WIDTH, HEIGHT),
        frame_bytes: bytes | None = None,
        truncate_screencap: bool = False,
        silent_handshake: bool = False,
    ):
        self.version = version
        self.size = size
        self.frame_bytes = (
            frame_bytes
            if frame_bytes is not None
            else bytes(range(1, size[0] * size[1] * 4 + 1))
        )
        self.truncate_screencap = truncate_screencap
        self.silent_handshake = silent_handshake
        self.requests: list[bytes] = []
        self.frames: list[tuple[int, bytes]] = []
        self.payloads: list[bytes] = []
        self._stopping = threading.Event()
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(1)
        self._endpoint = ("127.0.0.1", self._server.getsockname()[1])
        self.address = f"{self._endpoint[0]}:{self._endpoint[1]}"
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._error: BaseException | None = None

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stopping.set()
        # Nudge a blocking accept so the thread leaves promptly.
        try:
            socket.create_connection(self._endpoint, timeout=0.1).close()
        except OSError:
            pass
        self._thread.join(timeout=5)
        self._server.close()

    def _serve(self):
        while not self._stopping.is_set():
            try:
                connection, _ = self._server.accept()
            except OSError:
                return
            if self._stopping.is_set():
                connection.close()
                return
            with connection:
                connection.settimeout(5)
                try:
                    self._session(connection)
                except (OSError, ValueError):
                    pass

    def _session(self, connection):
        handshake = connection.recv(4)
        self.requests.append(handshake)
        if handshake != b"MAA\x00" or self.silent_handshake:
            return
        connection.sendall(HANDSHAKE_RESPONSE)
        while True:
            header = connection.recv(2)
            if len(header) < 2:
                return
            length = struct.unpack(">H", header)[0]
            command = connection.recv(length)
            if len(command) < length:
                return
            self.requests.append(command)
            self.frames.append((length, command))
            if command == b"VERN":
                connection.sendall(struct.pack(">I", self.version))
            elif command == b"SIZE":
                connection.sendall(struct.pack(">HH", *self.size))
            elif command == b"SCRN":
                if self.truncate_screencap:
                    connection.sendall(struct.pack(">I", len(self.frame_bytes)))
                    connection.sendall(self.frame_bytes[: len(self.frame_bytes) // 2])
                    return
                connection.sendall(struct.pack(">I", len(self.frame_bytes)))
                connection.sendall(self.frame_bytes)
            elif command.startswith(b"TUCH"):
                # The coordinates arrive inside the same length-framed payload
                # as the magic, which is what the real service indexes.
                self.payloads.append(command[len(b"TUCH") :])
            elif command == b"TERM":
                self.requests.append(b"TERM-DONE")
                return
            else:
                return


class TestHandshake:
    def test_connect_learns_size_and_version(self):
        with FakeService() as service:
            connection = PlayToolsConnection(service.address)
            connection.connect()
            try:
                assert connection.connected
                assert connection.size == (WIDTH, HEIGHT)
                assert connection.version == 3
            finally:
                connection.close()

    def test_connect_sends_handshake_then_queries(self):
        with FakeService() as service:
            with open_connection(service.address):
                pass
        assert service.requests[0] == b"MAA\x00"
        assert service.requests[1:3] == [b"VERN", b"SIZE"]

    def test_old_protocol_is_rejected(self):
        with FakeService(version=1) as service:
            connection = PlayToolsConnection(service.address)
            with pytest.raises(VersionRejected):
                connection.connect()
            assert not connection.connected

    def test_silent_service_times_out(self):
        with FakeService(silent_handshake=True) as service:
            connection = PlayToolsConnection(service.address, handshake_timeout=0.2)
            with pytest.raises((PlayToolsTimeout, ShortRead, PlayToolsError)):
                connection.connect()

    def test_unreachable_port_raises(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{probe.getsockname()[1]}"
        probe.close()
        connection = PlayToolsConnection(address, handshake_timeout=0.2)
        with pytest.raises(PlayToolsError, match="无法连接"):
            connection.connect()

    def test_malformed_address_is_rejected(self):
        with pytest.raises(PlayToolsError, match="host:port"):
            PlayToolsConnection("localhost").connect()


class TestScreencap:
    def test_returns_rgba_array_of_the_announced_size(self):
        with FakeService() as service:
            with open_connection(service.address) as connection:
                frame = connection.screencap()
        assert frame.shape == (HEIGHT, WIDTH, 4)
        assert frame.dtype == np.uint8
        assert frame[0, 0].tolist() == [1, 2, 3, 4]

    def test_length_mismatch_is_a_protocol_error(self):
        with FakeService(frame_bytes=b"\x00" * (HEIGHT * WIDTH * 3)) as service:
            with open_connection(service.address) as connection:
                with pytest.raises(ProtocolError, match="不符"):
                    connection.screencap()

    def test_truncated_frame_drops_the_connection(self):
        with FakeService(truncate_screencap=True) as service:
            connection = PlayToolsConnection(service.address)
            connection.connect()
            try:
                with pytest.raises((ShortRead, PlayToolsTimeout)):
                    connection.screencap()
            finally:
                connection.close()
            # A partial frame must not leave a usable connection behind.
            assert not connection.connected

    def test_screencap_after_close_reconnects(self):
        with FakeService() as service:
            connection = PlayToolsConnection(service.address)
            connection.connect()
            connection.close()
            assert not connection.connected
            connection.connect()
            try:
                assert connection.connected
            finally:
                connection.close()


class TestTouch:
    def test_tap_sends_began_and_ended_at_the_same_point(self):
        with FakeService() as service:
            with open_connection(service.address) as connection:
                connection.tap((3, 4), hold=0)
        assert len(service.payloads) == 2
        began, ended = service.payloads
        assert began[0] == 0 and ended[0] == 3
        assert began[1:] == ended[1:]
        assert struct.unpack(">HH", began[1:5]) == (3, 4)

    def test_tap_holds_the_contact_open(self):
        with FakeService() as service:
            with open_connection(service.address) as connection:
                start = time.monotonic()
                connection.tap((1, 1), hold=0.05)
                assert time.monotonic() - start >= 0.05

    def test_swipe_moves_between_endpoints_and_releases_last(self):
        points = [(1, 1), (2, 2), (3, 3), (4, 4)]
        with FakeService() as service:
            with open_connection(service.address) as connection:
                connection.swipe(points, duration=0, interval=0)
        assert [payload[0] for payload in service.payloads] == [0, 1, 1, 3]
        last = service.payloads[-1]
        assert struct.unpack(">HH", last[1:5]) == (4, 4)

    def test_swipe_releases_even_when_a_move_fails(self):
        points = [(1, 1), (2, 2), (3, 3)]
        with FakeService() as service:
            connection = PlayToolsConnection(service.address)
            connection.connect()
            sent = []
            real_send = connection._send_touch

            def flaky(payload):
                sent.append(payload[0])
                if payload[0] == 1:
                    raise PlayToolsTimeout("模拟中途失败")
                real_send(payload)

            connection._send_touch = flaky
            try:
                with pytest.raises(PlayToolsTimeout):
                    connection.swipe(points, duration=0)
            finally:
                connection.close()
        # The release must still be attempted after the failed move.
        assert sent == [0, 1, 3]

    def test_empty_swipe_is_rejected(self):
        with FakeService() as service:
            with open_connection(service.address) as connection:
                with pytest.raises(ValueError, match="至少需要一个点"):
                    connection.swipe([])

    def test_swipe_timed_paces_each_segment(self):
        """每段只花自己那份预算；抬手前原位补发静止帧把速度估计压到零。"""
        points = [(0, 0), (96, 0), (96, 10)]
        with FakeService() as service:
            with open_connection(service.address) as connection:
                start = time.monotonic()
                connection.swipe_timed(points, [400, 0])
                elapsed = time.monotonic() - start
        phases = [payload[0] for payload in service.payloads]
        assert phases[0] == 0 and phases[-1] == 3
        assert all(phase == 1 for phase in phases[1:-1])
        # 400ms 主轴预算 + 180ms 静止段，允许调度误差
        assert 0.5 <= elapsed < 1.4
        holds = service.payloads[-4:-1]
        for payload in holds:
            assert struct.unpack(">HH", payload[1:5]) == (96, 10)
        last = service.payloads[-1]
        assert struct.unpack(">HH", last[1:5]) == (96, 10)

    def test_swipe_timed_settle_can_be_disabled(self):
        points = [(0, 0), (40, 0)]
        with FakeService() as service:
            with open_connection(service.address) as connection:
                connection.swipe_timed(points, [20], settle_ms=0)
        # began + 细分 moves + ended，无额外静止帧
        assert service.payloads[-1][0] == 3
        move_count = len(service.payloads) - 2
        assert move_count <= 2

    def test_swipe_timed_releases_even_when_a_move_fails(self):
        points = [(0, 0), (96, 0)]
        with FakeService() as service:
            connection = PlayToolsConnection(service.address)
            connection.connect()
            sent = []
            real_send = connection._send_touch

            def flaky(payload):
                sent.append(payload[0])
                if payload[0] == 1 and sent.count(1) == 2:
                    raise PlayToolsTimeout("模拟中途失败")
                real_send(payload)

            connection._send_touch = flaky
            try:
                with pytest.raises(PlayToolsTimeout):
                    connection.swipe_timed(points, [60])
            finally:
                connection.close()
        assert sent[-1] == 3

    def test_swipe_timed_rejects_mismatched_segments(self):
        with FakeService() as service:
            with open_connection(service.address) as connection:
                with pytest.raises(ValueError, match="分段时长数量"):
                    connection.swipe_timed([(0, 0), (10, 0), (20, 0)], [100])

    def test_motion_phases_span_separate_calls(self):
        """BEGAN 跨调用保持按住，直到后续调用送达 ENDED。"""
        with FakeService() as service:
            with open_connection(service.address) as connection:
                connection.motion(0, (5, 6))
                connection.motion(1, (7, 8))
                connection.motion(3, (7, 8))
        assert [payload[0] for payload in service.payloads] == [0, 1, 3]
        assert struct.unpack(">HH", service.payloads[0][1:5]) == (5, 6)
        assert struct.unpack(">HH", service.payloads[-1][1:5]) == (7, 8)


class TestTerminate:
    def test_terminate_sends_the_command(self):
        with FakeService() as service:
            with open_connection(service.address) as connection:
                connection.terminate()
                deadline = time.monotonic() + 2
                while (
                    b"TERM-DONE" not in service.requests and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
        assert b"TERM" in service.requests

    def test_terminate_without_connection_is_a_noop(self):
        connection = PlayToolsConnection("127.0.0.1:1")
        connection.terminate()


class TestTouchFraming:
    """The service indexes the payload by fixed offsets, so the length prefix
    must cover the magic and the coordinates together."""

    def test_every_touch_frame_declares_its_full_length(self):
        with FakeService() as service:
            with open_connection(service.address) as connection:
                connection.tap((3, 4), hold=0)
        touch_frames = [
            (length, command)
            for length, command in service.frames
            if command.startswith(b"TUCH")
        ]
        assert len(touch_frames) == 2
        for length, command in touch_frames:
            assert length == len(command) == 10

    def test_touch_frame_carries_magic_phase_and_coordinates(self):
        with FakeService() as service:
            with open_connection(service.address) as connection:
                connection.tap((3, 4), hold=0)
        command = next(c for _, c in service.frames if c.startswith(b"TUCH"))
        assert command[:4] == b"TUCH"
        assert command[4] == 0
        assert struct.unpack(">HH", command[5:9]) == (3, 4)
        assert command[9] == 0
