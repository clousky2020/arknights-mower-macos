"""A Mower device backed by a PlayCover game window.

Mower addresses a 1920x1080 frame; PlayTools addresses the window's own pixels
and knows nothing about Mower's standard frame. This class is the only place
where those two coordinate systems meet: frames come back resized, and every
gesture is mapped to window pixels on the way out.

Deliberately not a subclass of ``Device``. That class exists to drive an
Android device over adb, and most of its machinery -- touch backend selection,
droidcast capture, scrcpy restarts, focus recovery -- describes problems a
PlayTools socket does not have. Inheriting it would mean carrying code paths
that can never run and stubbing behaviours that would silently do nothing.
"""

import os
import subprocess
import time
from contextlib import contextmanager
from typing import Iterable

import cv2
import numpy as np

from arknights_mower.utils.device.playcover import geometry, keepawake
from arknights_mower.utils.device.playcover.client import (
    PlayToolsConnection,
    PlayToolsError,
)
from arknights_mower.utils.device.playcover.geometry import (
    STANDARD_FRAME_HEIGHT,
    STANDARD_FRAME_WIDTH,
    ContentRect,
    GeometryError,
)
from arknights_mower.utils.device.playcover.protocol import ProtocolError, TouchPhase
from arknights_mower.utils.log import logger

#: How long ``launch`` waits for the service to accept a connection. The game
#: has to reach its first frame before PlayTools starts listening.
DEFAULT_LAUNCH_TIMEOUT = 120.0
#: Poll interval while waiting for the service to come up.
LAUNCH_POLL_SECONDS = 1.0
#: 恢复已有游戏进程时，端口持续拒绝连接多久就判定服务已死。进程还在但端口
#: 一直 refused，说明 PlayTools 服务没起来；等满 launch_timeout（120s）只是
#: 把两分钟浪费在一个已经死掉的服务上。游戏冷启动到第一帧通常远小于此值。
REFUSED_CONNECT_GRACE = 45.0
#: 恢复已有游戏进程时，服务持续"连得上却不吐数据"多久就判定为僵尸。实测签名：
#: 端口接受连接、握手正常，但读帧只收到 0 字节（或连接被重置），且从不自愈，
#: 唯一出路是重启游戏。等满 launch_timeout（120s）只是对着僵尸连几十次空转。
#: 略短于冷启动预算：正常游戏冷启动到首帧（本机实测 ~3s）产生的错误是 refused
#: 而非静默，不占用这条宽限。
SILENT_CONNECT_GRACE = 20.0
#: Bundle identifier PlayTools reports and PlayCover launches. Kept as the
#: fallback when a profile does not name its own bundle.
GAME_BUNDLE_ID = "com.hypergryph.arknights"


def _bundle_id() -> str:
    """Resolve the Bundle ID this process must launch, quit and match.

    A dual-open instance installs under its own Bundle ID, and PlayTools binds
    its port per Bundle, so the process-management commands cannot be hardcoded
    to the official package: two Mower processes each drive a different bundle.
    This reads the running profile's ``playcover_bundle_id`` and falls back to
    ``GAME_BUNDLE_ID`` when it is unset or no profile is loaded, keeping a
    single-instance setup on the official package unchanged.
    """
    from arknights_mower.utils import config

    conf = getattr(config, "conf", None)
    profile = getattr(conf, "device", None) if conf is not None else None
    value = (getattr(profile, "playcover_bundle_id", "") or "").strip()
    return value or GAME_BUNDLE_ID


def _launch_background() -> bool:
    """是否以不抢前台的方式（``open -g``）拉起游戏。

    默认开启：让游戏窗口留在用户当前画面之后，不打断前台工作。无配置或读取
    失败时按开启处理，与单实例用户「启动即置前」的老行为相反——这是有意为
    之，因为用户可显式关掉该开关回到抢前台的行为。
    """
    from arknights_mower.utils import config

    conf = getattr(config, "conf", None)
    profile = getattr(conf, "device", None) if conf is not None else None
    return bool(getattr(profile, "playcover_launch_background", True))


#: How long ``launch`` waits for a closed game to leave the process table.
GAME_QUIT_TIMEOUT = 30.0
#: 退出请求无效（游戏卡在后台、锁屏界面时 ``quit`` 常常没反应）后，先 SIGTERM
#: 再 SIGKILL 的等待时间。留一个卡死的进程只会让下一次 launch 拿不到端口。
GAME_FORCE_KILL_GRACE = 10.0
#: 服务连着但连续这么多次给不出画面，就当作已经卡死。PlayTools 的监听还在、
#: 握手也正常，只是不再应答截图：重连多少次都是同一个结果，只能结束进程重开。
SERVICE_SILENCE_LIMIT = 3
#: 沉默次数按地址记在模块级：每个任务都会新建 device 实例，记在实例上永远
#: 攒不到阈值，卡死的服务就这么一轮轮空转下去。
_SILENT_FRAMES: dict[str, int] = {}


class DeviceUnavailable(ConnectionError):
    """The PlayTools service could not be reached."""


class PlayCoverDevice:
    """Drive the PlayCover game window through the PlayTools service.

    The connection is opened lazily and reopened on demand, so constructing a
    device does not require a running game; ``connect`` is what a caller uses
    to find out whether one is.
    """

    def __init__(
        self,
        address: str,
        *,
        content_rect: ContentRect | tuple[int, int, int, int] | None = None,
        adb_bin: str = "",
        launch_timeout: float = DEFAULT_LAUNCH_TIMEOUT,
        prevent_sleep: bool = True,
    ) -> None:
        self.address = address
        self._client = PlayToolsConnection(address)
        self._prevent_sleep = prevent_sleep
        self._content_rect = (
            _coerce_rect(content_rect) if content_rect is not None else None
        )
        self._profiled_size: tuple[int, int] | None = None
        self._upscale_warned_for_size: tuple[int, int] | None = None
        self._closed = False
        # 标记 launch() 正在自愈。其间 capture_frame 不再旁路触发 _restart_silent_service，
        # 否则"重开循环验帧→静默→重开→又验帧"会层层套嵌成无界递归。
        self._in_launch = False
        self.adb_bin = adb_bin
        self.launch_timeout = launch_timeout
        #: PlayTools has no adb behaviour to force.
        self.force_input_tap = False
        self.session_control = None
        self._device_id = address

    # -- identification ----------------------------------------------------

    @property
    def device_id(self) -> str:
        return self._device_id

    @device_id.setter
    def device_id(self, value: str) -> None:
        self._device_id = value

    @property
    def game_package(self) -> str:
        return GAME_BUNDLE_ID

    @property
    def content_rect(self) -> ContentRect:
        """Where the game画面 sits inside the window.

        Resolved on first use from the live window size, because guessing a
        rectangle before a frame has been seen would silently mis-map taps.
        """
        if self._content_rect is None:
            width, height = self.window_size
            self._content_rect = geometry.standard_content_rect(width, height)
            self._warn_if_upscaling(self._content_rect)
        return self._content_rect

    @property
    def window_size(self) -> tuple[int, int]:
        self._ensure_connected()
        with self._service_errors():
            return self._client.size

    # -- connection --------------------------------------------------------

    def connect(self) -> None:
        """Open the service connection and remember the window geometry."""
        self._check_open()
        with self._service_errors():
            self._client.connect()
            size = self._client.size
        if self._profiled_size is not None and size != self._profiled_size:
            # A resized window invalidates a rectangle detected earlier.
            logger.info(
                "PlayCover 窗口尺寸变化 %s -> %s，重新检测内容矩形",
                self._profiled_size,
                size,
            )
            self._content_rect = None
        self._profiled_size = size
        if self._content_rect is None:
            self._content_rect = geometry.standard_content_rect(*size)
        self._warn_if_upscaling(self._content_rect)

    @property
    def connected(self) -> bool:
        return self._client.connected

    def _warn_if_upscaling(self, rect: ContentRect) -> None:
        """Warn once per window size when capture must upscale toward the standard frame.

        PlayCover renders the game into a canvas that tracks the window size, and
        ``crop_and_resize`` maps that canvas to the fixed ``(1080, 1920)`` standard
        frame. When the content rectangle is smaller than the frame, the resize
        magnifies pixels the source never had, and template matching degrades the
        same way a blurry screenshot would. This is not a black frame or a dead
        capture thread, so nothing recovers on its own: the window (or its
        PlayCover resolution setting) has to grow back. Warn once for each distinct
        window size so a normal reconnect does not spam the log.
        """
        if rect.width >= STANDARD_FRAME_WIDTH and rect.height >= STANDARD_FRAME_HEIGHT:
            self._upscale_warned_for_size = None
            return
        if self._upscale_warned_for_size == (rect.width, rect.height):
            return
        self._upscale_warned_for_size = (rect.width, rect.height)
        logger.warning(
            "PlayCover 内容条带 %d×%d 低于基准 %d×%d，截图需放大重采样，识别会退化为糊图；"
            "请将游戏窗口保持最大化（勿拖动或改尺寸）后重启游戏。",
            rect.width,
            rect.height,
            STANDARD_FRAME_WIDTH,
            STANDARD_FRAME_HEIGHT,
        )

    def _ensure_connected(self) -> None:
        self._check_open()
        if not self._client.connected:
            self.connect()

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("设备已关闭")

    @contextmanager
    def _service_errors(self):
        """Report wire-level failures as "the service is not usable".

        Callers of this backend treat an unreachable game and a peer that stops
        answering as one condition: the device cannot be driven right now, so
        the work waits instead of ending. Letting the protocol's own exception
        types escape would read as an unexpected bug and kill the run.
        """
        try:
            yield
        except (PlayToolsError, ProtocolError) as exc:
            # 对端停止应答（读超时）时 socket 仍然算"已连接"，恢复逻辑会以为
            # 服务还活着，于是每次调用都卡在同一条死连接上重试，永远走不到
            # 关闭重开。协议层一失败就断开，让下一次调用重新连接。
            self._client.close()
            raise DeviceUnavailable(str(exc)) from exc

    def close(self) -> None:
        self._closed = True
        self._client.close()

    def reconnect(self, *, retries: int = 3, restarts: int = 0) -> None:
        """Re-establish the service connection, starting the game if allowed.

        ``restarts`` matches the ``Device`` signature. One restart is enough
        here: the service lives inside the game, so a single ``launch`` either
        brings it back or the endpoint is not coming up at all.
        """
        last_error: Exception | None = None
        for attempt in range(max(retries, 1)):
            try:
                self._client.close()
                self.connect()
                return
            except (DeviceUnavailable, PlayToolsError) as exc:
                last_error = exc
                logger.debug(
                    "重连第 %d 次未成功（共 %d 次）：%s",
                    attempt + 1,
                    max(retries, 1),
                    exc,
                )
                if attempt + 1 < max(retries, 1):
                    time.sleep(LAUNCH_POLL_SECONDS)
        if restarts > 0:
            logger.info(
                "重连 %d 次未成功，改为重启游戏：%s", max(retries, 1), last_error
            )
            self.launch()
            return
        logger.warning(
            "重连 %d 次仍无法连接 %s：%s", max(retries, 1), self.address, last_error
        )
        raise DeviceUnavailable(f"无法连接 {self.address}: {last_error}")

    def check_current_focus(self) -> bool:
        """Report whether this call had to restore the device.

        ``True`` means the caller's cached frame is stale because the device
        state changed, which is the same contract ``Device`` follows: a game
        that is already reachable needs no recovery, so the frame still stands,
        and one that is not gets started again.
        """
        if self._closed or self._client.connected:
            return False
        try:
            self.connect()
        except (DeviceUnavailable, PlayToolsError, OSError) as exc:
            logger.debug("空闲重连未能连上服务：%s", exc)
        else:
            logger.debug("空闲重连已恢复服务")
            return True
        try:
            self.launch()
        except (DeviceUnavailable, PlayToolsError, OSError) as exc:
            logger.warning("恢复服务失败，本轮不再尝试：%s", exc)
            return False
        return True

    @property
    def is_avd_like(self) -> bool:
        """This backend injects touches directly; it is never AVD-like."""
        return False

    @property
    def supports_keyevent(self) -> bool:
        """PlayTools carries touches only; callers must tap the on-screen button."""
        return False

    @property
    def owns_simulator(self) -> bool:
        """The game window is the device here; there is no emulator to stop."""
        return False

    @property
    def recovers_by_restart(self) -> bool:
        """Recovering a dead service here means starting the game again.

        Nothing else can bring the endpoint back: the PlayTools service lives
        inside the game process, so an idle shutdown leaves no socket to
        reconnect to until the game runs once more.
        """
        return True

    @property
    def maa_needs_adb(self) -> bool:
        """PlayTools carries frames and touches; MAA must not open an adb server."""
        return False

    @property
    def maa_touch_option(self) -> str:
        """MAA reaches this window only through PlayTools touch injection.

        The other touch modes talk to an Android device over adb, which this
        backend does not have, so a configured ``maatouch`` cannot connect here.
        """
        return "MacPlayTools"

    # -- frames ------------------------------------------------------------

    def capture_frame(self) -> np.ndarray:
        """Return one standard 1920x1080 RGB frame."""
        try:
            self._ensure_connected()
            with self._service_errors():
                raw = self._client.screencap()
        except DeviceUnavailable as exc:
            # 连接阶段也要算：服务半死时握手照样成功，卡住的是随后的读帧。
            if _is_silent_failure(exc):
                self._note_silent_service()
            raise
        _SILENT_FRAMES.pop(self.address, None)
        frame = geometry.crop_and_resize(raw, self.content_rect)
        geometry.assert_standard_frame(frame)
        return frame

    def _note_silent_service(self) -> None:
        """Restart a game whose service keeps accepting but never answers."""
        # launch() 正在自愈：它自己会"重开 + 超时升级"处理无帧服务。此处若再触发
        # _restart_silent_service（内部又调 launch），会在重开验帧循环里嵌套 launch，
        # 对持续不出帧的僵尸形成无界递归。故让路给 launch。
        if self._in_launch:
            return
        count = _SILENT_FRAMES.get(self.address, 0) + 1
        if count < SERVICE_SILENCE_LIMIT:
            _SILENT_FRAMES[self.address] = count
            return
        _SILENT_FRAMES[self.address] = 0
        logger.warning(
            "服务连续 %d 次连接成功却给不出画面，结束游戏后重开",
            SERVICE_SILENCE_LIMIT,
        )
        self._restart_silent_service()

    def _restart_silent_service(self) -> None:
        """Close the game behind a mute service and open it again.

        Fallback for a service observed silent outside ``launch`` (e.g. a live
        game whose render stalls mid-task). ``launch`` now verifies a frame
        itself, so this path is suppressed while ``launch`` runs — guarded by the
        ``_in_launch`` check in ``_note_silent_service`` — to avoid nesting launches.
        """
        self._client.close()
        _quit_game()
        if not _wait_for_game_exit(GAME_QUIT_TIMEOUT) and not _force_quit_game():
            logger.warning("结束游戏失败，下次截图再试")
            return
        _open_game()
        try:
            self.launch()
        except (DeviceUnavailable, PlayToolsError, OSError) as exc:
            logger.warning("重开游戏后服务仍未就绪：%s", exc)

    def standard_frame(self) -> np.ndarray:
        return self.capture_frame()

    def screencap(self, *, recover: bool = True):
        """Return the ``(payload, rgb, gray)`` triple ``Recognizer`` unpacks.

        Mower's recognizer calls this rather than ``capture_frame``, and keeps
        the payload slot for backends that hand back encoded bytes. PlayTools
        decodes on its side, so the slot stays ``None`` exactly as it does for
        the adb backend.
        """
        img = self.capture_frame()
        gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        return None, img, gray

    def rebuild_screenshot(self) -> None:
        """Nothing to rebuild: every frame reconnects if the socket dropped."""
        return None

    def rebuild_input(self) -> bool:
        """Nothing to rebuild; ``True`` signals input is usable."""
        return True

    # -- input -------------------------------------------------------------

    def tap(self, point: tuple[int, int]) -> None:
        self._ensure_connected()
        with self._service_errors():
            for window_point in geometry.gesture_to_window([point], self.content_rect):
                self._client.tap(window_point)

    def swipe(
        self, start: tuple[int, int], end: tuple[int, int], duration: int = 100
    ) -> None:
        self.swipe_ext([start, end], [duration])

    def swipe_ext(
        self,
        points: list[tuple[int, int]],
        durations: list[int],
        up_wait: int = 200,
        *,
        capture=False,
    ):
        """Replay a standard-frame gesture in window pixels.

        ``capture`` asks for a frame taken while the finger is still down. The
        PlayTools protocol has no such hook, so the frame is taken before the
        release is sent; callers that request it get a frame consistent with
        the gesture, just not one captured mid-press. The frame keeps the
        ``(payload, rgb, gray)`` shape ``Recognizer.set_frame`` unpacks.
        """
        self._ensure_connected()
        if not points:
            raise ValueError("手势至少需要一个点")
        window_points = geometry.gesture_to_window(points, self.content_rect)
        total = sum(float(value) for value in durations) / 1000.0
        nominal = total if total > 0 else 0.1
        frame = None
        if capture:
            frame = self.screencap(recover=False)
        with self._service_errors():
            # 分段时长与相邻路径点一一对应时按段回放：无惯性慢收尾的滑动若被
            # 匀速重放，抬手瞬间仍带着满速，iOS 滚动列表会持续惯性漂移。
            # 全零时长没有预算可摊，走名义时长的匀速路径。
            if (
                total > 0
                and len(window_points) == len(points)
                and len(durations) == len(points) - 1
            ):
                self._client.swipe_timed(
                    window_points, [float(value) for value in durations]
                )
            else:
                self._client.swipe(window_points, duration=nominal)
        if up_wait > 0:
            time.sleep(up_wait / 1000.0)
        return frame

    def motion_events(self, kind: str, points: Iterable[tuple[int, int]]) -> None:
        """Feed held-pointer events through, matching ``Device.motion_events``.

        卫戍协议需要跨调用按住手指（DOWN → MOVE×N → UP）。PlayTools 的 TUCH
        命令同样按相位逐帧投递、BEGAN 一直保持到 ENDED，正好一一对应；节奏由
        调用方的调用间隔决定，与 ADB 端 `input motionevent` 跨命令保留按下状态
        的语义一致。坐标从标准帧映射到窗口像素，复用 swipe 的同一条换算路径
        （连续重复点会被合并，与手势去重规则相同）。
        """
        batch = [(int(x), int(y)) for x, y in points]
        if kind not in {"DOWN", "MOVE", "UP"} or not batch:
            raise ValueError("无效的触控事件")
        phase = {
            "DOWN": TouchPhase.BEGAN,
            "MOVE": TouchPhase.MOVED,
            "UP": TouchPhase.ENDED,
        }[kind]
        self._ensure_connected()
        window_points = geometry.gesture_to_window(batch, self.content_rect)
        with self._service_errors():
            for window_point in window_points:
                self._client.motion(phase, window_point)

    def send_keyevent(self, keycode: int) -> None:
        """Unsupported: the protocol injects touches only.

        Raising is deliberate. Silently accepting a key event would let a
        caller believe the game received a BACK press it never saw.
        """
        raise NotImplementedError(f"PlayCover 后端不支持按键事件（keycode={keycode}）")

    def send_text(self, text: str) -> None:
        raise NotImplementedError("PlayCover 后端不支持文本输入")

    def return_home(self) -> None:
        raise NotImplementedError("PlayCover 后端无法返回桌面")

    # -- application lifecycle ---------------------------------------------

    def _hold_display(self) -> None:
        """游戏在跑：点亮显示器并阻止息屏（截图依赖窗口实时渲染）。"""
        if self._prevent_sleep:
            keepawake.display_hold()

    def _release_display(self) -> None:
        """游戏已关：允许屏幕按空闲策略自然休眠，下个任务窗口再点亮。"""
        if self._prevent_sleep:
            keepawake.display_release()

    def launch(self) -> None:
        """Start the game and wait for the service to accept connections."""
        self._check_open()
        if self._client.connected:
            self._hold_display()
            return
        # 自愈期间置标记：capture_frame 不再旁路触发 _restart_silent_service→launch，
        # 避免重开验帧循环里嵌套 launch 造成无界递归。finally 保证异常路径也复位。
        self._in_launch = True
        try:
            self._launch_recovering()
        finally:
            self._in_launch = False

    def _launch_recovering(self) -> None:
        """launch 的重开与校验主体；仅在 ``launch`` 置好 ``_in_launch`` 后调用。

        依赖 ``launch`` 设置的 ``_in_launch`` 标记来抑制 ``capture_frame`` 的旁路自动
        重启，避免重开验帧循环里嵌套 ``launch``。不要单独调用本方法。
        """
        # A running game is not necessarily a dead one: PlayTools only starts
        # listening once the game reaches its first frame, so a window that was
        # opened a moment ago still has nothing to connect to. Give it the same
        # budget as a fresh start before deciding the service is gone.
        running = _game_running()
        logger.info(
            "准备恢复 PlayTools 服务：游戏进程%s，进程号 %s",
            "仍在运行" if running else "未运行",
            " ".join(_game_pids()) or "无",
        )
        if running and not self._connect_within(
            self.launch_timeout, refused_grace=REFUSED_CONNECT_GRACE
        ):
            logger.info("游戏进程仍在但服务无应答，重新启动游戏")
            _quit_game()
            if not _wait_for_game_exit(GAME_QUIT_TIMEOUT):
                logger.warning(
                    "关闭游戏后 %.0fs 内进程仍在运行，强制结束",
                    GAME_QUIT_TIMEOUT,
                )
                if not _force_quit_game():
                    raise DeviceUnavailable(
                        f"关闭游戏后 {GAME_QUIT_TIMEOUT:.0f}s 内进程仍在运行，"
                        "强制结束后仍未退出"
                    )
            logger.info("游戏进程已退出，重新打开游戏")
        if not _game_running():
            _open_game()
        # 重开后的服务可能"接受连接却永不吐帧"——与重启前要防的僵尸完全相同。这里
        # 复用同一套"连接+出一帧"的校验：只握手成功不算恢复，必须真出一帧。否则会把
        # 僵尸服务判成健康返回，让上层在无法识别的场景上无限空转。
        deadline = time.monotonic() + self.launch_timeout
        attempt = 0
        last_error: Exception | None = None
        previous = ""
        while time.monotonic() < deadline:
            attempt += 1
            try:
                self.connect()
                self.capture_frame()
            except (DeviceUnavailable, PlayToolsError) as exc:
                last_error = exc
                previous = self._report_connect_failure(
                    "重开游戏后校验服务", attempt, deadline, exc, previous
                )
                self._client.close()
                time.sleep(LAUNCH_POLL_SECONDS)
                continue
            logger.debug("重开游戏后第 %d 次已出帧，服务已恢复", attempt)
            self._hold_display()
            return
        logger.warning(
            "重开游戏后 %.0f 秒内服务始终无帧应答 %s，共尝试 %d 次，最后一次错误：%s",
            self.launch_timeout,
            self.address,
            attempt,
            last_error,
        )
        raise DeviceUnavailable(
            f"重启游戏后 {self.launch_timeout:.0f}s 内服务仍无帧应答 {self.address}"
        )

    def _connect_within(
        self, timeout: float, *, refused_grace: float | None = None
    ) -> bool:
        """Connect and prove the service answers, within ``timeout`` seconds.

        The handshake alone does not prove health: a zombie service still
        accepts connections but never returns a frame. ``screencap`` is the
        cheapest round trip that exercises the answering side.

        ``refused_grace`` caps how long a port that keeps refusing connections
        is waited on: refused means nothing is listening, so a running game
        whose service died can be restarted instead of burning the full budget.

        A service that accepts connections but never returns data (0-byte read
        timeouts / reset connections) is likewise restarted after
        ``SILENT_CONNECT_GRACE``: the observed zombie never self-heals, so
        retrying against it just burns the budget.
        """
        deadline = time.monotonic() + timeout
        refused_deadline = None
        silent_deadline = None
        silent_grace = SILENT_CONNECT_GRACE
        attempt = 0
        previous = ""
        while True:
            attempt += 1
            try:
                self.connect()
                self.capture_frame()
                if attempt > 1:
                    logger.info("服务已恢复应答（第 %d 次尝试）", attempt)
                return True
            except (DeviceUnavailable, PlayToolsError) as exc:
                previous = self._report_connect_failure(
                    "连接", attempt, deadline, exc, previous
                )
                self._client.close()
                now = time.monotonic()
                if refused_grace is not None and _is_connection_refused(exc):
                    if refused_deadline is None:
                        refused_deadline = now + refused_grace
                    elif now >= refused_deadline:
                        logger.warning(
                            "端口持续拒绝连接 %.0f 秒，判定 PlayTools 服务未启动",
                            refused_grace,
                        )
                        return False
                if _is_service_silent(exc):
                    if silent_deadline is None:
                        silent_deadline = now + silent_grace
                    elif now >= silent_deadline:
                        logger.warning(
                            "服务持续 %.0f 秒连得上但不吐数据，判定为僵尸服务",
                            silent_grace,
                        )
                        return False
                else:
                    silent_deadline = None
                if now >= deadline:
                    logger.warning(
                        "服务在 %.0f 秒内始终未应答，共尝试 %d 次，最后一次错误：%s",
                        timeout,
                        attempt,
                        exc,
                    )
                    return False
                time.sleep(LAUNCH_POLL_SECONDS)

    @staticmethod
    def _report_connect_failure(
        stage: str,
        attempt: int,
        deadline: float,
        exc: Exception,
        previous: str,
    ) -> str:
        """Log one failed attempt, keeping a long wait from flooding the log.

        The reason a service stays unreachable matters far more than how many
        times it was tried, so the first attempt, every change of error and
        every tenth attempt are what reach the log.
        """
        message = str(exc)
        remaining = max(deadline - time.monotonic(), 0.0)
        if attempt == 1 or message != previous or attempt % 10 == 0:
            logger.debug(
                "%s第 %d 次未成功，剩余 %.0f 秒：%s", stage, attempt, remaining, message
            )
        return message

    def exit(self) -> None:
        """Close the game, then drop the socket.

        The service's own TERM command is not enough: it stops answering
        without ending the process, which leaves a window that holds the port
        but serves nothing. Asking the application to quit is what actually
        closes it, so the endpoint is free for the next ``launch``.
        """
        if not self._client.connected:
            return
        try:
            with self._service_errors():
                self._client.terminate()
        finally:
            self._client.close()
        _quit_game()
        self._release_display()

    def exit_after_task_stop(self) -> None:
        """停止大型任务后关闭当前游戏，不重连或重新启动设备。

        ADB 后端用 force-stop 立刻断掉对局；这里的等价手段是 osascript
        quit——MAA 接管期间本连接的 socket 可能已经失联，quit 不依赖它，
        锁屏下同样生效。socket 还活着时先 TERM 再断开，让端口留下和
        ``exit`` 一样的干净状态。与 ``exit`` 的区别正在于此：游戏必须被
        关掉，哪怕连接已经不在。
        """
        self._check_open()
        logger.info("大型任务已停止，立即退出游戏")
        if self._client.connected:
            try:
                with self._service_errors():
                    self._client.terminate()
            finally:
                self._client.close()
        _quit_game()
        self._release_display()


def _is_silent_failure(exc: Exception) -> bool:
    """Whether the service took the connection but never answered."""
    message = str(exc).lower()
    return "超时" in message or "timeout" in message


def _is_connection_refused(exc: Exception) -> bool:
    """Whether the port itself refused the connection (nothing listening)."""
    message = str(exc).lower()
    return (
        "connection refused" in message
        or "errno 61" in message
        or "拒绝连接" in message
    )


def _is_service_silent(exc: Exception) -> bool:
    """Whether the service accepted the connection but never returned data.

    The observed zombie signature: handshake succeeds, then the frame read
    times out with 0 bytes received, or the connection is reset mid-read.
    """
    message = str(exc)
    return (
        "已收到 0 字节" in message or "读取失败" in message or "连接提前关闭" in message
    )


def _game_pids() -> list[str]:
    """Every process id matching the game, oldest first."""
    try:
        result = subprocess.run(
            ["pgrep", "-f", f"{_bundle_id()}.app/Arknights"],
            check=False,
            timeout=10,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("无法查询游戏进程: %s", exc)
        return []
    if result.returncode != 0:
        return []
    return result.stdout.split()


def _game_running() -> bool:
    """Whether the game process is in the process table."""
    return bool(_game_pids())


def _wait_for_game_exit(timeout: float) -> bool:
    """Wait until the game has left the process table."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _game_running():
            return True
        time.sleep(LAUNCH_POLL_SECONDS)
    return not _game_running()


def _force_quit_game() -> bool:
    """End the game even when it ignores the quit request.

    A process that keeps the window but never serves the port blocks every
    later ``launch``; SIGTERM then SIGKILL is the only way left. Returns
    whether the process table is clear afterwards.
    """
    for signal_name, grace in (
        ("-TERM", GAME_FORCE_KILL_GRACE),
        ("-KILL", GAME_FORCE_KILL_GRACE),
    ):
        pids = _game_pids()
        if not pids:
            return True
        for pid in pids:
            try:
                subprocess.run(
                    ["kill", signal_name, pid],
                    check=False,
                    timeout=10,
                    capture_output=True,
                    text=True,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("结束游戏进程 %s 失败: %s", pid, exc)
        if _wait_for_game_exit(grace):
            logger.info("已强制结束游戏进程（%s）", signal_name.lstrip("-"))
            return True
    return not _game_running()


def _open_game() -> None:
    """Ask PlayCover to launch the game without waiting for it."""
    bundle = _bundle_id()
    # 后台模式下加 ``-g``：启动但不把窗口提到最前、不抢焦点。
    bg = _launch_background()
    head = ["open", "-g"] if bg else ["open"]
    try:
        result = subprocess.run(
            [*head, "-b", bundle],
            check=False,
            timeout=30,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceUnavailable(f"无法启动游戏: {exc}") from exc
    if result.returncode != 0:
        # A dual-open instance may not be registered with LaunchServices under
        # its own Bundle ID, so ``open -b`` fails even though the .app exists in
        # PlayCover's directory. Launch it by path as a fallback.
        app_path = os.path.expanduser(
            f"~/Library/Containers/io.playcover.PlayCover/Applications/{bundle}.app"
        )
        logger.debug(
            "按包名启动 %s 失败（返回码 %d：%s），改用应用路径",
            bundle,
            result.returncode,
            (result.stderr or "").strip() or "无输出",
        )
        try:
            fallback = subprocess.run(
                [*head, app_path],
                check=False,
                timeout=30,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeviceUnavailable(f"无法启动游戏: {exc}") from exc
        if fallback.returncode != 0:
            logger.warning(
                "按路径启动游戏失败，返回码 %d：%s",
                fallback.returncode,
                (fallback.stderr or "").strip() or "无输出",
            )
            return
    logger.debug("已请求启动游戏 %s", bundle)


def _quit_game() -> None:
    """Ask the running game to close itself.

    Addressed by bundle id rather than name: the application registers no
    display name PlayCover resolves, and ``quit`` is honoured even while the
    window is behind a lock screen.
    """
    bundle = _bundle_id()
    try:
        result = subprocess.run(
            ["osascript", "-e", f'tell application id "{bundle}" to quit'],
            check=False,
            timeout=30,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("关闭游戏失败: %s", exc)
        return
    if result.returncode != 0:
        logger.warning(
            "关闭游戏失败，返回码 %d：%s",
            result.returncode,
            (result.stderr or "").strip() or "无输出",
        )
        return
    logger.debug("已请求游戏退出")


def _coerce_rect(rect: ContentRect | Iterable[int]) -> ContentRect:
    if isinstance(rect, ContentRect):
        return rect
    values = tuple(rect)
    if len(values) != 4:
        raise GeometryError(f"content_rect 需要 4 个整数，收到 {values!r}")
    return ContentRect(*(int(value) for value in values))
