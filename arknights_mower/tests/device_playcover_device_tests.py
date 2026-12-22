"""Tests for the PlayCover device: coordinate mapping and protocol handoff."""

from unittest.mock import MagicMock, Mock

import numpy as np
import pytest

from arknights_mower.utils.device.playcover import device as playcover_device
from arknights_mower.utils.device.playcover import geometry
from arknights_mower.utils.device.playcover.client import PlayToolsError
from arknights_mower.utils.device.playcover.device import (
    DeviceUnavailable,
    PlayCoverDevice,
)
from arknights_mower.utils.device.playcover.geometry import (
    STANDARD_FRAME_HEIGHT,
    STANDARD_FRAME_WIDTH,
    ContentRect,
    GeometryError,
)


class RecordingClient:
    """Stand in for ``PlayToolsConnection`` and record the wire coordinates."""

    def __init__(self, size=(2560, 1440), version=4):
        self._size = size
        self._version = version
        self.connected = False
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[list[tuple[int, int]], float]] = []
        self.motions: list[tuple[int, tuple[int, int]]] = []
        self.timed_calls = 0
        self.terminated = 0
        self.connects = 0
        self.frames: list[np.ndarray] = []

    def connect(self):
        self.connects += 1
        self.connected = True

    def close(self):
        self.connected = False

    @property
    def size(self):
        if not self.connected:
            raise PlayToolsError("未连接")
        return self._size

    @property
    def version(self):
        return self._version

    def screencap(self):
        if not self.connected:
            raise PlayToolsError("未连接")
        if self.frames:
            return self.frames.pop(0)
        return np.zeros((self._size[1], self._size[0], 4), dtype=np.uint8)

    def tap(self, point, *, hold=0.05):
        self.taps.append(tuple(point))

    def swipe(self, points, *, duration=0.5, interval=0.01):
        self.swipes.append(([tuple(p) for p in points], duration))

    def swipe_timed(self, points, durations_ms):
        self.timed_calls += 1
        self.swipes.append(([tuple(p) for p in points], sum(durations_ms) / 1000.0))

    def motion(self, phase, point):
        self.motions.append((phase, tuple(point)))

    def terminate(self):
        self.terminated += 1


@pytest.fixture(autouse=True)
def no_game_process(monkeypatch):
    """Keep the suite off the real game.

    ``exit`` asks the application to quit and ``launch`` polls until the service
    answers, so an unstubbed run would close or reopen whatever the machine is
    running and wait out the launch timeout.
    """
    monkeypatch.setattr(
        "arknights_mower.utils.device.playcover.device._quit_game", lambda: None
    )
    monkeypatch.setattr(
        "arknights_mower.utils.device.playcover.device._open_game", lambda: None
    )
    monkeypatch.setattr(
        "arknights_mower.utils.device.playcover.device._game_running", lambda: False
    )


# 模块导入时（autouse 尚未把 _open_game 换成 no-op）留存真身，供启动参数用例直调。
_REAL_OPEN_GAME = playcover_device._open_game


def build_device(
    size=(2560, 1440), rect=None, prevent_sleep=False
) -> tuple[PlayCoverDevice, RecordingClient]:
    """默认关闭防休眠钩子，避免普通用例真的拉起 caffeinate。"""
    device = PlayCoverDevice(
        "127.0.0.1:1717", content_rect=rect, prevent_sleep=prevent_sleep
    )
    client = RecordingClient(size=size)
    device._client = client
    return device, client


class TestCoordinateMapping:
    def test_tap_maps_standard_frame_to_window_pixels(self):
        device, client = build_device()
        device.tap((960, 540))
        assert client.taps == [(1280, 720)]

    def test_tap_at_origin_stays_at_origin(self):
        device, client = build_device()
        device.tap((0, 0))
        assert client.taps == [(0, 0)]

    def test_tap_at_last_standard_pixel_reaches_window_edge(self):
        device, client = build_device()
        # The last addressable standard pixel maps inside the window.
        device.tap((STANDARD_FRAME_WIDTH - 1, STANDARD_FRAME_HEIGHT - 1))
        ((x, y),) = client.taps
        assert 0 <= x < 2560 and 0 <= y < 1440

    def test_swipe_preserves_endpoints_and_drops_duplicates(self):
        device, client = build_device()
        device.swipe_ext([(100, 100), (100, 100), (500, 500)], [100, 200], up_wait=0)
        points, _ = client.swipes[0]
        assert points[0] == (133, 133)
        assert points[-1] == (667, 667)
        assert (133, 133) != points[-1]

    def test_swipe_duration_converts_milliseconds_to_seconds(self):
        device, client = build_device()
        device.swipe_ext([(0, 0), (100, 100)], [400], up_wait=0)
        _, duration = client.swipes[0]
        assert duration == pytest.approx(0.4)

    def test_swipe_with_zero_total_duration_still_gets_nominal_duration(self):
        device, client = build_device()
        device.swipe_ext([(0, 0), (100, 100)], [0], up_wait=0)
        _, duration = client.swipes[0]
        assert duration > 0

    def test_swipe_rejects_empty_path(self):
        device, _ = build_device()
        with pytest.raises(ValueError):
            device.swipe_ext([], [], up_wait=0)

    def test_swipe_returns_frame_when_capture_requested(self):
        device, _ = build_device()
        frame = device.swipe_ext([(0, 0), (10, 10)], [100], up_wait=0, capture=True)
        _, rgb, gray = frame
        assert rgb.shape == (STANDARD_FRAME_HEIGHT, STANDARD_FRAME_WIDTH, 3)
        assert gray.shape == (STANDARD_FRAME_HEIGHT, STANDARD_FRAME_WIDTH)

    def test_swipe_returns_none_without_capture(self):
        device, _ = build_device()
        assert device.swipe_ext([(0, 0), (10, 10)], [100], up_wait=0) is None

    def test_swipe_ext_uses_segment_timed_replay(self):
        """分段时长与路径点对齐时按段回放，保住无惯性滑动的慢收尾。"""
        device, client = build_device()
        device.swipe_ext([(100, 100), (800, 100), (800, 300)], [200, 140], up_wait=0)
        assert client.timed_calls == 1
        assert client.swipes == [([(133, 133), (1067, 133), (1067, 400)], 0.34)]

    def test_swipe_ext_falls_back_when_points_deduplicated(self):
        """重复点被换算合并后段数对不齐，退回整体匀速回放。"""
        device, client = build_device()
        device.swipe_ext([(100, 100), (100, 100), (500, 500)], [100, 200], up_wait=0)
        assert client.timed_calls == 0
        assert len(client.swipes) == 1

    def test_motion_events_maps_phases_and_window_pixels(self):
        """卫戍按住拖拽：相位映射 BEGAN/MOVED/ENDED，坐标走标准帧→窗口换算。"""
        device, client = build_device()
        device.motion_events("DOWN", [(960, 540)])
        device.motion_events("MOVE", [(960, 480), (960, 420)])
        device.motion_events("UP", [(960, 420)])
        assert client.motions == [
            (0, (1280, 720)),
            (1, (1280, 640)),
            (1, (1280, 560)),
            (3, (1280, 560)),
        ]
        assert client.connects == 1

    def test_motion_events_rejects_invalid_input_before_connecting(self):
        device, client = build_device()
        with pytest.raises(ValueError, match="无效的触控事件"):
            device.motion_events("HOLD", [(1, 1)])
        with pytest.raises(ValueError, match="无效的触控事件"):
            device.motion_events("UP", [])
        assert client.connects == 0
        assert client.motions == []

    def test_motion_events_coerces_float_points(self):
        device, client = build_device()
        device.motion_events("DOWN", [(960.7, 540.2)])
        assert client.motions == [(0, (1280, 720))]


class TestContentRect:
    def test_explicit_rect_is_used_for_mapping(self):
        device, client = build_device(rect=(100, 50, 1920, 1080))
        device.tap((0, 0))
        assert client.taps == [(100, 50)]

    def test_rect_is_derived_from_window_when_absent(self):
        device, _ = build_device(size=(2560, 1440))
        device.connect()
        assert device.content_rect == ContentRect(0, 0, 2560, 1440)

    def test_non_16_9_window_gets_centred_rect(self):
        device, _ = build_device(size=(2560, 1200))
        device.connect()
        rect = device.content_rect
        assert rect.aspect == pytest.approx(16 / 9, rel=1e-3)
        assert rect.x > 0 or rect.y > 0

    def test_window_resize_invalidates_cached_rect(self):
        device, client = build_device(size=(2560, 1440))
        device.connect()
        first = device.content_rect
        client._size = (1280, 720)
        device.connect()
        assert device.content_rect != first
        assert device.content_rect == ContentRect(0, 0, 1280, 720)

    def test_rect_accepts_plain_tuple(self):
        device, client = build_device(rect=(10, 20, 1920, 1080))
        device.tap((0, 0))
        assert client.taps == [(10, 20)]

    def test_rect_rejects_wrong_length(self):
        with pytest.raises(GeometryError):
            PlayCoverDevice("127.0.0.1:1", content_rect=(0, 0, 1920))


class TestUpscaleWarning:
    """内容条带低于基准时，连接处按尺寸去重地给出 WARNING。"""

    @pytest.fixture(autouse=True)
    def isolated_logger(self, monkeypatch, caplog):
        import logging

        from arknights_mower.utils import log

        monkeypatch.setattr(log.logger, "handlers", [caplog.handler])
        monkeypatch.setattr(log.logger, "propagate", False)
        caplog.set_level(logging.DEBUG, logger=log.logger.name)

    @staticmethod
    def _upscale_warnings(caplog):
        import logging

        return [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and "低于基准" in record.getMessage()
        ]

    def test_small_canvas_warns_on_connect(self, caplog):
        device, _ = build_device(size=(1280, 720))
        device.connect()
        warnings = self._upscale_warnings(caplog)
        assert len(warnings) == 1
        assert "1280×720" in warnings[0]

    def test_canvas_meeting_standard_is_silent(self, caplog):
        device, _ = build_device(size=(2560, 1440))
        device.connect()
        assert self._upscale_warnings(caplog) == []

    def test_reconnect_same_size_does_not_repeat_warning(self, caplog):
        device, _ = build_device(size=(1280, 720))
        device.connect()
        device.connect()
        assert len(self._upscale_warnings(caplog)) == 1

    def test_explicit_small_rect_also_warns(self, caplog):
        device, _ = build_device(size=(2560, 1440), rect=(0, 120, 1226, 690))
        device.connect()
        warnings = self._upscale_warnings(caplog)
        assert len(warnings) == 1
        assert "1226×690" in warnings[0]

    def test_resize_back_to_standard_clears_dedup(self, caplog):
        device, client = build_device(size=(1280, 720))
        device.connect()
        client._size = (2560, 1440)
        device.connect()
        assert len(self._upscale_warnings(caplog)) == 1
        client._size = (1280, 720)
        device.connect()
        assert len(self._upscale_warnings(caplog)) == 2


class TestFrames:
    def test_capture_returns_standard_frame(self):
        device, client = build_device()
        client.frames.append(np.zeros((1440, 2560, 4), dtype=np.uint8))
        frame = device.capture_frame()
        assert frame.shape == (STANDARD_FRAME_HEIGHT, STANDARD_FRAME_WIDTH, 3)
        assert frame.dtype == np.uint8

    def test_capture_resizes_content_that_does_not_fill_window(self):
        device, client = build_device(rect=(0, 120, 2560, 1200))
        raw = np.zeros((1440, 2560, 4), dtype=np.uint8)
        raw[120:1320, :, :3] = 200
        client.frames.append(raw)
        frame = device.capture_frame()
        assert frame.shape == (STANDARD_FRAME_HEIGHT, STANDARD_FRAME_WIDTH, 3)
        assert frame.mean() == pytest.approx(200, abs=2)

    def test_a_frame_that_times_out_drops_the_dead_connection(self):
        """对端不应答时 socket 还连着，恢复逻辑会以为服务还在。"""
        device, client = build_device()
        device.connect()

        def timeout():
            raise PlayToolsError("读取 4 字节超时，已收到 0 字节")

        client.screencap = timeout
        with pytest.raises(DeviceUnavailable):
            device.capture_frame()
        assert client.connected is False
        assert device.connected is False

    def test_a_mute_service_is_restarted_after_repeated_failures(self):
        """连着但不给画面，重连多少次都一样，只能结束进程重开。"""
        playcover_device._SILENT_FRAMES.clear()
        device, client = build_device()
        device.connect()

        def timeout():
            raise PlayToolsError("读取 4 字节超时，已收到 0 字节")

        client.screencap = timeout
        restart = Mock()
        device._restart_silent_service = restart
        for _ in range(playcover_device.SERVICE_SILENCE_LIMIT):
            with pytest.raises(DeviceUnavailable):
                device.capture_frame()
        restart.assert_called_once_with()

    def test_a_refused_connection_is_not_counted_as_silence(self):
        """端口拒绝说明服务没起来，该交给 launch 处理，不是沉默。"""
        playcover_device._SILENT_FRAMES.clear()
        device = PlayCoverDevice("127.0.0.1:1")

        class Refusing:
            connected = False

            def connect(self):
                raise PlayToolsError(
                    "无法连接 127.0.0.1:1：[Errno 61] Connection refused"
                )

            def close(self):
                pass

        device._client = Refusing()
        for _ in range(playcover_device.SERVICE_SILENCE_LIMIT + 1):
            with pytest.raises(DeviceUnavailable):
                device.capture_frame()
        assert playcover_device._SILENT_FRAMES == {}

    def test_one_good_frame_clears_the_silence_count(self):
        playcover_device._SILENT_FRAMES.clear()
        device, client = build_device()
        device.connect()

        def timeout():
            raise PlayToolsError("读取 4 字节超时，已收到 0 字节")

        frames = [timeout] * (playcover_device.SERVICE_SILENCE_LIMIT - 1)
        restart = Mock()
        device._restart_silent_service = restart
        for raise_frame in frames:
            client.screencap = raise_frame
            with pytest.raises(DeviceUnavailable):
                device.capture_frame()
        client.screencap = lambda: np.zeros((1440, 2560, 4), dtype=np.uint8)
        device.capture_frame()
        client.screencap = timeout
        with pytest.raises(DeviceUnavailable):
            device.capture_frame()
        restart.assert_not_called()

    def test_standard_frame_and_capture_agree_on_the_same_input(self):
        device, client = build_device()

        def raw():
            return np.full((1440, 2560, 4), 7, dtype=np.uint8)

        client.frames.extend([raw(), raw()])
        assert np.array_equal(device.standard_frame(), device.capture_frame())


class TestConnectionLifecycle:
    def test_connect_raises_device_unavailable_on_protocol_failure(self):
        device = PlayCoverDevice("127.0.0.1:1")

        class Broken:
            connected = False

            def connect(self):
                raise PlayToolsError("拒绝连接")

            def close(self):
                pass

        device._client = Broken()
        with pytest.raises(DeviceUnavailable):
            device.connect()

    def test_check_current_focus_false_while_the_service_still_answers(self):
        device, client = build_device()
        device.connect()
        assert device.check_current_focus() is False
        # A reachable service needs no recovery, so the caller keeps its frame.
        assert client.connects == 1

    def test_check_current_focus_true_after_restoring_a_dropped_service(self):
        device, client = build_device()
        device.connect()
        client.close()
        assert device.check_current_focus() is True
        assert client.connects == 2

    def test_check_current_focus_false_once_closed(self):
        device, _ = build_device()
        device.close()
        assert device.check_current_focus() is False

    def test_check_current_focus_false_when_connect_fails(self):
        device = PlayCoverDevice("127.0.0.1:1")

        class Broken:
            connected = False

            def connect(self):
                raise PlayToolsError("拒绝连接")

            def close(self):
                pass

        device._client = Broken()
        device.launch = Mock(side_effect=DeviceUnavailable("无法启动游戏"))
        assert device.check_current_focus() is False

    def test_check_current_focus_launches_a_game_that_is_not_running(self):
        """An idle shutdown closes the game, so focus recovery has to reopen it."""
        launched = []
        device, client = build_device()
        client.connected = False
        device.connect = Mock(side_effect=DeviceUnavailable("服务未启动"))
        device.launch = Mock(side_effect=lambda: launched.append(True))
        assert device.check_current_focus() is True
        assert launched == [True]

    def test_operations_after_close_raise(self):
        device, _ = build_device()
        device.close()
        with pytest.raises(RuntimeError):
            device.tap((0, 0))

    def test_reconnect_reopens_the_service(self):
        device, client = build_device()
        device.connect()
        client.close()
        device.reconnect(retries=1)
        assert client.connected is True
        assert client.connects == 2

    def test_reconnect_raises_after_exhausting_retries(self):
        device = PlayCoverDevice("127.0.0.1:1")

        class Broken:
            connected = False

            def connect(self):
                raise PlayToolsError("拒绝连接")

            def close(self):
                pass

        device._client = Broken()
        with pytest.raises(DeviceUnavailable):
            device.reconnect(retries=2)

    def test_connect_within_gives_up_quickly_on_a_silent_service(self, monkeypatch):
        """连得上但只收到 0 字节的僵尸服务，短宽限内判死，不等满预算。"""
        monkeypatch.setattr(playcover_device, "SILENT_CONNECT_GRACE", 0.0)

        class Silent:
            connected = False
            size = (1920, 1080)

            def connect(self):
                self.connected = True

            def capture(self):
                raise PlayToolsError("读取 4 字节超时，已收到 0 字节")

            def close(self):
                self.connected = False

        silent = Silent()
        device = PlayCoverDevice("127.0.0.1:1")
        device._client = silent
        device.capture_frame = lambda: silent.capture()

        assert device._connect_within(120, refused_grace=45) is False

    def test_connect_within_does_not_count_refused_as_silence(self, monkeypatch):
        """冷启动的 refused 不消耗静默宽限，服务恢复后返回成功。"""
        monkeypatch.setattr(playcover_device, "SILENT_CONNECT_GRACE", 0.0)
        device, client = build_device()
        client.frames.append(np.zeros((1440, 2560, 4), dtype=np.uint8))

        errors = [
            PlayToolsError("读取 4 字节超时，已收到 0 字节"),
            PlayToolsError("无法连接 127.0.0.1:1：[Errno 61] Connection refused"),
        ]

        def flaky_connect():
            if errors:
                raise errors.pop(0)
            client.connected = True

        device.connect = flaky_connect
        assert device._connect_within(120, refused_grace=45) is True

    def test_connect_within_silence_counter_resets_on_other_errors(self, monkeypatch):
        """非静默错误（如 refused）会重置静默计时，需再次积累才判僵尸。"""
        monkeypatch.setattr(playcover_device, "SILENT_CONNECT_GRACE", 0.0)
        device, client = build_device()
        client.frames.append(np.zeros((1440, 2560, 4), dtype=np.uint8))

        errors = [
            PlayToolsError("读取 4 字节超时，已收到 0 字节"),
            PlayToolsError("无法连接 127.0.0.1:1：[Errno 61] Connection refused"),
            PlayToolsError("读取 4 字节超时，已收到 0 字节"),
            PlayToolsError("读取 4 字节超时，已收到 0 字节"),
        ]

        def alternating():
            if errors:
                raise errors.pop(0)
            raise AssertionError("不应走到成功分支")

        device.connect = alternating
        assert device._connect_within(120, refused_grace=45) is False
        assert (
            not errors
        )  # 第四次（连续第二个静默错误）触发判死，未耗尽 errors 之外的重试

    def test_reconnect_starts_the_game_when_a_restart_is_allowed(self, monkeypatch):
        """An idle shutdown leaves no socket to reconnect to until the game runs."""

        class DeadUntilLaunched:
            connected = False

            def __init__(self):
                self.launched = False
                self.connects = 0

            def connect(self):
                self.connects += 1
                if not self.launched:
                    raise PlayToolsError("拒绝连接")
                self.connected = True

            def close(self):
                self.connected = False

            @property
            def size(self):
                return (2560, 1440)

            def screencap(self):
                # 启动后服务应能出一帧；补上它，用例才如实表示"已恢复的健康服务"。
                if not self.connected:
                    raise PlayToolsError("未连接")
                return np.zeros((1440, 2560, 4), dtype=np.uint8)

        device, _ = build_device()
        client = DeadUntilLaunched()
        device._client = client
        opened = []

        def open_game():
            opened.append(True)
            client.launched = True

        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._open_game", open_game
        )
        device.reconnect(retries=1, restarts=1)
        assert opened == [True]
        assert client.connected is True

    def test_exit_terminates_the_game(self):
        device, client = build_device()
        device.connect()
        device.exit()
        assert client.terminated == 1

    def test_exit_asks_the_application_to_quit(self, monkeypatch):
        """The service's TERM leaves the process alive, so exit must also quit it."""
        quit_game = MagicMock()
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", quit_game
        )
        device, client = build_device()
        device.connect()
        device.exit()
        quit_game.assert_called_once_with()

    def test_exit_is_a_noop_when_not_connected(self):
        device, client = build_device()
        device.exit()
        assert client.terminated == 0

    def test_exit_after_task_stop_quits_game_without_a_connection(self, monkeypatch):
        """卫戍等 MAA 任务停止后 socket 可能已失联，关游戏不能依赖它。"""
        quit_game = MagicMock()
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", quit_game
        )
        device, client = build_device()
        device.exit_after_task_stop()
        quit_game.assert_called_once_with()
        assert client.connects == 0

    def test_exit_after_task_stop_closes_live_connection(self, monkeypatch):
        quit_game = MagicMock()
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", quit_game
        )
        device, client = build_device()
        device.connect()
        device.exit_after_task_stop()
        assert client.terminated == 1
        assert client.connected is False
        quit_game.assert_called_once_with()

    def test_exit_after_task_stop_rejects_closed_device(self):
        device, _ = build_device()
        device.close()
        with pytest.raises(RuntimeError):
            device.exit_after_task_stop()


class TestKeepawakeLifecycle:
    """屏幕层防息屏随游戏开合：launch 成功持有，关游戏释放。"""

    def _spy(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            playcover_device.keepawake,
            "display_hold",
            lambda: calls.append("hold") or True,
        )
        monkeypatch.setattr(
            playcover_device.keepawake,
            "display_release",
            lambda: calls.append("release"),
        )
        return calls

    def test_launch_cold_start_holds_display(self, monkeypatch):
        calls = self._spy(monkeypatch)
        device, _ = build_device(prevent_sleep=True)
        device.launch()
        assert calls == ["hold"]

    def test_launch_reuse_connected_holds_display(self, monkeypatch):
        calls = self._spy(monkeypatch)
        device, _ = build_device(prevent_sleep=True)
        device.connect()
        device.launch()
        assert calls == ["hold"]

    def test_launch_failure_does_not_hold(self, monkeypatch):
        calls = self._spy(monkeypatch)
        device, client = build_device(prevent_sleep=True)
        device.launch_timeout = 0.05

        def refuse():
            raise PlayToolsError("连接被拒绝")

        client.connect = refuse
        with pytest.raises(DeviceUnavailable):
            device.launch()
        assert calls == []

    def test_exit_releases_display(self, monkeypatch):
        calls = self._spy(monkeypatch)
        device, _ = build_device(prevent_sleep=True)
        device.connect()
        device.exit()
        assert calls == ["release"]

    def test_exit_after_task_stop_releases_display(self, monkeypatch):
        calls = self._spy(monkeypatch)
        device, _ = build_device(prevent_sleep=True)
        device.connect()
        device.exit_after_task_stop()
        assert calls == ["release"]

    def test_prevent_sleep_false_skips_every_hook(self, monkeypatch):
        calls = self._spy(monkeypatch)
        device = PlayCoverDevice("127.0.0.1:1717", prevent_sleep=False)
        device._client = RecordingClient()
        device.launch()
        device.exit()
        device.connect()
        device.exit_after_task_stop()
        assert calls == []

    def test_launch_reuses_a_game_that_is_still_starting(self, monkeypatch):
        """A window opened a moment ago has no service yet; that is not a dead one."""
        quit_game = MagicMock()
        open_game = MagicMock()
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", quit_game
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._open_game", open_game
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._game_running", lambda: True
        )
        device, client = build_device()
        device.launch()
        quit_game.assert_not_called()
        open_game.assert_not_called()
        assert client.connects >= 1

    def test_launch_closes_a_window_whose_service_stopped_answering(self, monkeypatch):
        """A dead service outlives its window, and opening it again changes nothing."""
        order = []
        quit_game = MagicMock(side_effect=lambda: order.append("quit"))
        open_game = MagicMock(side_effect=lambda: order.append("open"))
        running = iter([True, False])
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", quit_game
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._open_game", open_game
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._game_running",
            lambda: next(running, False),
        )
        device, _ = build_device()
        device._connect_within = lambda timeout, **kwargs: False
        device.launch()
        assert order == ["quit", "open"]

    def test_launch_relaunch_requires_a_frame_not_just_handshake(self, monkeypatch):
        """重启后能连上却从不出帧的服务仍是僵尸，launch 必须报错而非谎报恢复。"""
        running = iter([True, False])
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", MagicMock()
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._open_game", MagicMock()
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._game_running",
            lambda: next(running, False),
        )
        device, client = build_device()
        device.launch_timeout = 0.05
        device._connect_within = lambda timeout, **kwargs: False

        def no_frame():
            raise PlayToolsError("读取超时")

        device.capture_frame = no_frame
        with pytest.raises(DeviceUnavailable):
            device.launch()
        # 握手确实成功过：证明失败源于"连上无帧"，而非连不上。
        assert client.connects >= 1

    def test_launch_silent_service_does_not_recurse(self, monkeypatch):
        """持续"能连无帧"时，launch 靠自身超时收敛，不再旁路触发嵌套重启。"""
        running = iter([True, False])
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", MagicMock()
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._open_game", MagicMock()
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._game_running",
            lambda: next(running, False),
        )
        device, client = build_device()
        device.launch_timeout = 0.05
        device._connect_within = lambda timeout, **kwargs: False
        restart = MagicMock()
        monkeypatch.setattr(device, "_restart_silent_service", restart)

        def silent_screencap():
            raise PlayToolsError("读取超时，已收到 0 字节")

        client.screencap = silent_screencap
        with pytest.raises(DeviceUnavailable):
            device.launch()
        # launch 期间 _in_launch 抑制 capture_frame 的旁路自动重启：不得嵌套调用 _restart_silent_service
        restart.assert_not_called()

    def test_silent_capture_still_restarts_outside_launch(self, monkeypatch):
        """抑制只限 launch 内：非 launch 态连续无帧仍应旁路触发重启，别把正常自愈一起关掉。"""
        device, client = build_device()
        device.connect()
        # 清掉可能残留的计数，保证按本用例的次数收敛。
        playcover_device._SILENT_FRAMES.pop(device.address, None)
        restart = MagicMock()
        monkeypatch.setattr(device, "_restart_silent_service", restart)

        def silent_screencap():
            raise PlayToolsError("读取超时，已收到 0 字节")

        client.screencap = silent_screencap
        assert device._in_launch is False
        for _ in range(playcover_device.SERVICE_SILENCE_LIMIT):
            with pytest.raises(DeviceUnavailable):
                device.capture_frame()
        restart.assert_called_once_with()
        playcover_device._SILENT_FRAMES.pop(device.address, None)

    def test_launch_force_kills_a_game_that_ignores_the_quit(self, monkeypatch):
        """A stuck window never frees the port, so quit is not the last word."""
        force_quit = MagicMock(return_value=True)
        running = iter([True, False])
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", MagicMock()
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._open_game", MagicMock()
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._force_quit_game", force_quit
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._wait_for_game_exit",
            lambda timeout: False,
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._game_running",
            lambda: next(running, False),
        )
        device, client = build_device()
        device._connect_within = lambda timeout, **kwargs: False
        device.launch()
        force_quit.assert_called_once_with()
        assert client.connects == 1

    def test_force_quit_escalates_to_sigkill(self, monkeypatch):
        """SIGTERM is polite; a process that survives it gets SIGKILL."""
        signals = []
        waits = iter([False, True])
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._game_pids",
            lambda: ["4321"],
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._wait_for_game_exit",
            lambda timeout: next(waits, True),
        )

        def record(command, **kwargs):
            signals.append(command)
            return MagicMock(returncode=0)

        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device.subprocess.run", record
        )
        assert playcover_device._force_quit_game() is True
        assert signals == [["kill", "-TERM", "4321"], ["kill", "-KILL", "4321"]]

    def test_launch_opens_a_game_that_is_not_running(self, monkeypatch):
        open_game = MagicMock()
        quit_game = MagicMock()
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._quit_game", quit_game
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._open_game", open_game
        )
        device, client = build_device()
        device.launch()
        quit_game.assert_not_called()
        open_game.assert_called_once_with()
        assert client.connects == 1


class TestLaunchBackground:
    """``open -g`` 让游戏窗口留在用户前台工作之后，不抢焦点。"""

    def _run_game(self, monkeypatch, *, background, primary_returncode=0):
        commands = []

        def record(command, **kwargs):
            first = len(commands) == 0
            commands.append(command)
            return MagicMock(returncode=primary_returncode if first else 0)

        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._bundle_id",
            lambda: "com.hypergryph.arknights",
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device._launch_background",
            lambda: background,
        )
        monkeypatch.setattr(
            "arknights_mower.utils.device.playcover.device.subprocess.run", record
        )
        _REAL_OPEN_GAME()
        return commands

    def test_background_launch_passes_g(self, monkeypatch):
        (command,) = self._run_game(monkeypatch, background=True)
        assert command[:3] == ["open", "-g", "-b"]
        assert command[-1] == "com.hypergryph.arknights"

    def test_foreground_launch_omits_g(self, monkeypatch):
        (command,) = self._run_game(monkeypatch, background=False)
        assert command[:2] == ["open", "-b"]
        assert "-g" not in command

    def test_path_fallback_keeps_background_flag(self, monkeypatch):
        commands = self._run_game(monkeypatch, background=True, primary_returncode=1)
        assert len(commands) == 2
        assert commands[1][:2] == ["open", "-g"]


class TestUnsupportedOperations:
    def test_key_event_is_reported_not_silently_dropped(self):
        device, _ = build_device()
        with pytest.raises(NotImplementedError):
            device.send_keyevent(4)

    def test_send_text_is_reported(self):
        device, _ = build_device()
        with pytest.raises(NotImplementedError):
            device.send_text("博士")

    def test_return_home_is_reported(self):
        device, _ = build_device()
        with pytest.raises(NotImplementedError):
            device.return_home()


class TestDeviceContract:
    def test_is_not_avd_like(self):
        device, _ = build_device()
        assert device.is_avd_like is False

    def test_supports_keyevent_is_false(self):
        device, _ = build_device()
        assert device.supports_keyevent is False

    def test_rebuild_input_reports_usable(self):
        device, _ = build_device()
        assert device.rebuild_input() is True

    def test_rebuild_screenshot_is_a_noop(self):
        device, _ = build_device()
        assert device.rebuild_screenshot() is None

    def test_game_package_is_the_bundle_identifier(self):
        device, _ = build_device()
        assert device.game_package == "com.hypergryph.arknights"

    def test_maa_needs_no_adb(self):
        device, _ = build_device()
        # There is no adb server behind a PlayCover window.
        assert device.maa_needs_adb is False

    def test_maa_touch_option_is_the_playtools_injector(self):
        device, _ = build_device()
        # The adb touch modes cannot reach this window, so the backend names its
        # own injector instead of leaving the configured mode in place.
        assert device.maa_touch_option == "MacPlayTools"

    def test_does_not_own_a_simulator_to_stop(self):
        device, _ = build_device()
        # Stopping "the simulator" is meaningless: the game window is the device.
        assert device.owns_simulator is False

    def test_recovery_may_restart_the_game(self):
        device, _ = build_device()
        # The service lives inside the game, so a dead endpoint has no other way
        # back than starting the game again.
        assert device.recovers_by_restart is True

    def test_launch_returns_immediately_when_already_connected(self):
        device, client = build_device()
        device.connect()
        before = client.connects
        device.launch()
        assert client.connects == before


class TestGeometryRoundTrip:
    def test_tap_round_trips_through_window_mapping(self):
        rect = ContentRect(0, 0, 2560, 1440)
        for point in [(0, 0), (960, 540), (1919, 1079)]:
            window = geometry.frame_to_window(point, rect)
            back = geometry.window_to_frame(window, rect)
            assert abs(back[0] - point[0]) <= 1
            assert abs(back[1] - point[1]) <= 1


class TestPlayCoverDeviceAdapter:
    """The adapter is the seam between the saved profile and a live device."""

    def _configuration(self, address="127.0.0.1:1717"):
        return type("Configuration", (), {"adb": address})()

    def test_builds_a_device_for_the_configured_address(self, monkeypatch):
        from arknights_mower.utils import config
        from arknights_mower.utils.device.application import PlayCoverDeviceAdapter

        profile = type(
            "Profile",
            (),
            {
                "playcover_content_rect": [0, 0, 2560, 1440],
                "playcover_prevent_sleep": False,
            },
        )()
        monkeypatch.setattr(
            config, "conf", type("Conf", (), {"device": profile})(), raising=False
        )
        device = PlayCoverDeviceAdapter()._build(self._configuration())
        assert device.address == "127.0.0.1:1717"
        assert device.content_rect == ContentRect(0, 0, 2560, 1440)

    def test_derives_the_rect_when_the_profile_leaves_it_empty(self, monkeypatch):
        from arknights_mower.utils import config
        from arknights_mower.utils.device.application import PlayCoverDeviceAdapter

        profile = type(
            "Profile",
            (),
            {"playcover_content_rect": [], "playcover_prevent_sleep": False},
        )()
        monkeypatch.setattr(
            config, "conf", type("Conf", (), {"device": profile})(), raising=False
        )
        device = PlayCoverDeviceAdapter()._build(self._configuration())
        assert device._content_rect is None

    def test_rejects_a_missing_address(self, monkeypatch):
        from arknights_mower.utils import config
        from arknights_mower.utils.device.application import PlayCoverDeviceAdapter

        profile = type(
            "Profile",
            (),
            {"playcover_content_rect": [], "playcover_prevent_sleep": False},
        )()
        monkeypatch.setattr(
            config, "conf", type("Conf", (), {"device": profile})(), raising=False
        )
        with pytest.raises(DeviceUnavailable):
            PlayCoverDeviceAdapter()._build(self._configuration(address=""))

    def test_start_launches_the_game_and_releases_the_probe(self, monkeypatch):
        from arknights_mower.utils import config
        from arknights_mower.utils.device.application import PlayCoverDeviceAdapter

        profile = type(
            "Profile",
            (),
            {"playcover_content_rect": [], "playcover_prevent_sleep": False},
        )()
        monkeypatch.setattr(
            config, "conf", type("Conf", (), {"device": profile})(), raising=False
        )
        adapter = PlayCoverDeviceAdapter()
        launched = []
        closed = []

        class Probe:
            def launch(self):
                launched.append(self)

            def close(self):
                closed.append(self)

        probe = Probe()
        monkeypatch.setattr(adapter, "_build", lambda configuration: probe)

        adapter.start(self._configuration())

        assert launched == [probe]
        assert closed == [probe]

    def test_start_releases_the_probe_when_launch_fails(self, monkeypatch):
        from arknights_mower.utils import config
        from arknights_mower.utils.device.application import PlayCoverDeviceAdapter

        profile = type(
            "Profile",
            (),
            {"playcover_content_rect": [], "playcover_prevent_sleep": False},
        )()
        monkeypatch.setattr(
            config, "conf", type("Conf", (), {"device": profile})(), raising=False
        )
        adapter = PlayCoverDeviceAdapter()
        closed = []

        class Probe:
            def launch(self):
                raise DeviceUnavailable("启动后 120s 内未能连接 127.0.0.1:1717")

            def close(self):
                closed.append(self)

        probe = Probe()
        monkeypatch.setattr(adapter, "_build", lambda configuration: probe)

        with pytest.raises(DeviceUnavailable):
            adapter.start(self._configuration())
        assert closed == [probe]
