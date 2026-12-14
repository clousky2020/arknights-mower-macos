"""PlayCover keepawake（caffeinate 子进程）的离线行为测试。

不真正启动 caffeinate：用 monkeypatch 替换 sys.platform、shutil.which、
subprocess.Popen，只验证参数、幂等、释放与降级逻辑。
"""

import os

import pytest

from arknights_mower.utils.device.playcover import keepawake as ka


class FakeProc:
    """记录 terminate/kill 调用的假子进程。"""

    def __init__(self):
        self.pid = 4242
        self.terminates = 0
        self.kills = 0

    def poll(self):
        return None  # 视为仍存活

    def terminate(self):
        self.terminates += 1

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.kills += 1


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    """每例前后清空模块级缓存，避免状态遗留到后续测试。"""
    ka._procs.clear()
    monkeypatch.setattr(ka, "_caffeinate", None)
    yield
    ka._procs.clear()


def _fake_macos(monkeypatch, which_result="/usr/bin/caffeinate"):
    monkeypatch.setattr(ka.sys, "platform", "darwin")
    monkeypatch.setattr(ka.shutil, "which", lambda _name: which_result)
    launched = []

    def fake_popen(argv, **kwargs):
        proc = FakeProc()
        launched.append((argv, kwargs, proc))
        return proc

    monkeypatch.setattr(ka.subprocess, "Popen", fake_popen)
    return launched


def test_non_mac_is_noop(monkeypatch):
    monkeypatch.setattr(ka.sys, "platform", "linux")
    launched = []
    monkeypatch.setattr(ka.subprocess, "Popen", lambda *a, **k: launched.append(a))
    assert ka.is_available() is False
    assert ka.system_hold() is False
    assert ka.display_hold() is False
    assert ka.screen_hold() is False
    assert launched == []  # 非 macOS 不启动任何进程


def test_missing_caffeinate_is_noop(monkeypatch):
    monkeypatch.setattr(ka.sys, "platform", "darwin")
    monkeypatch.setattr(ka.shutil, "which", lambda _name: None)
    launched = []
    monkeypatch.setattr(ka.subprocess, "Popen", lambda *a, **k: launched.append(a))
    assert ka.is_available() is False
    assert ka.system_hold() is False
    assert launched == []


def test_system_hold_argv_binds_pid(monkeypatch):
    launched = _fake_macos(monkeypatch)
    assert ka.system_hold() is True
    argv, kwargs, _ = launched[0]
    assert argv[0] == "/usr/bin/caffeinate"
    # -i -s 防空闲/整机睡眠，-w 绑定本进程 pid 以随进程退出自动回收
    assert argv[1:4] == ["-i", "-s", "-w"]
    assert argv[4] == str(os.getpid())
    assert kwargs.get("start_new_session") is True


def test_display_hold_argv_points_wakes(monkeypatch):
    launched = _fake_macos(monkeypatch)
    assert ka.display_hold() is True
    argv, _, _ = launched[0]
    # -u 点亮、-d 防息屏、-t 兜底寿命、-w 宿主进程被硬杀时随其回收
    assert argv[:6] == [
        "/usr/bin/caffeinate",
        "-u",
        "-d",
        "-t",
        str(ka._DISPLAY_MAX_SECONDS),
        "-w",
    ]
    assert argv[6] == str(os.getpid())


def test_hold_is_idempotent(monkeypatch):
    launched = _fake_macos(monkeypatch)
    assert ka.system_hold() is True
    assert ka.system_hold() is True
    assert ka.display_hold() is True
    assert ka.display_hold() is True
    # 每层只应启动一个进程
    assert len(launched) == 2


def test_release_terminates_and_clears(monkeypatch):
    launched = _fake_macos(monkeypatch)
    ka.system_hold()
    ka.display_hold()
    sys_proc = launched[0][2]
    disp_proc = launched[1][2]
    ka.display_release()
    assert disp_proc.terminates == 1
    assert "display" not in ka._procs
    assert sys_proc.terminates == 0  # 系统层不受屏幕层释放影响
    ka.system_release()
    assert sys_proc.terminates == 1
    assert ka._procs == {}


def test_release_without_hold_is_noop(monkeypatch):
    _fake_macos(monkeypatch)
    # 未持有时释放不应报错，也不影响状态
    ka.system_release()
    ka.display_release()
    assert ka._procs == {}


def test_popen_oserror_degrades(monkeypatch):
    monkeypatch.setattr(ka.sys, "platform", "darwin")
    monkeypatch.setattr(ka.shutil, "which", lambda _name: "/usr/bin/caffeinate")

    def boom(*_a, **_k):
        raise OSError("exec failed")

    monkeypatch.setattr(ka.subprocess, "Popen", boom)
    assert ka.system_hold() is False
    assert ka.display_hold() is False
    assert ka.screen_hold() is False
    assert ka._procs == {}


def test_screen_hold_argv_wakes_and_prevents_sleep(monkeypatch):
    """全程层用 -u -d 点亮并防息屏、长 -t 兜底、-w 绑定本进程随退回收。"""
    launched = _fake_macos(monkeypatch)
    assert ka.screen_hold() is True
    argv, kwargs, _ = launched[0]
    assert argv[:6] == [
        "/usr/bin/caffeinate",
        "-u",
        "-d",
        "-t",
        str(ka._PROCESS_SCREEN_MAX_SECONDS),
        "-w",
    ]
    assert argv[6] == str(os.getpid())
    assert kwargs.get("start_new_session") is True


def test_screen_hold_idempotent(monkeypatch):
    launched = _fake_macos(monkeypatch)
    assert ka.screen_hold() is True
    assert ka.screen_hold() is True
    assert len(launched) == 1  # 只起一个


def test_screen_and_display_layers_are_independent(monkeypatch):
    """全程层与屏幕层是两个键位：游戏 exit 释放屏幕层绝不能撤销 24h 全程层。"""
    launched = _fake_macos(monkeypatch)
    assert ka.screen_hold() is True
    assert ka.display_hold() is True
    screen_proc = launched[0][2]
    disp_proc = launched[1][2]
    assert ka._procs["screen"] is screen_proc
    assert ka._procs["display"] is disp_proc
    # 关游戏：只释放屏幕层，全程层必须仍在
    ka.display_release()
    assert disp_proc.terminates == 1
    assert screen_proc.terminates == 0
    assert "screen" in ka._procs
    # 进程退出：才释放全程层
    ka.screen_release()
    assert screen_proc.terminates == 1
    assert "screen" not in ka._procs


def test_second_hold_after_process_died_resawns(monkeypatch):
    launched = _fake_macos(monkeypatch)

    class DeadThenAlive(FakeProc):
        def poll(self):
            return 0  # 已退出

    monkeypatch.setattr(
        ka.subprocess,
        "Popen",
        lambda argv, **k: (
            launched.append((argv, k, DeadThenAlive())),
            launched[-1][2],
        )[1],
    )
    ka.system_hold()
    assert len(launched) == 1
    # 已存活的判断基于 poll；进程已退出时应重新拉起
    ka.system_hold()
    assert len(launched) == 2


# -- 接点判定：屏幕层随游戏开合持放；兜底释放按预设与开关 gating ----------------


def _make_control():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from arknights_mower.utils.device.application import DeviceControl

    return DeviceControl(lambda: SimpleNamespace(adb="127.0.0.1:1717"), MagicMock())


def _patch_device(monkeypatch, *, preset, prevent_sleep):
    from types import SimpleNamespace

    monkeypatch.setattr(
        "arknights_mower.utils.config.conf",
        SimpleNamespace(
            device=SimpleNamespace(
                preset_id=preset,
                playcover_prevent_sleep=prevent_sleep,
                playcover_content_rect=None,
            )
        ),
    )


def test_release_helper_gates_on_preset_and_switch(monkeypatch):
    from arknights_mower.utils.device.endpoint_identity import PLAYCOVER_PRESET
    from arknights_mower.utils.device.playcover import keepawake as k

    control = _make_control()
    calls = []
    monkeypatch.setattr(k, "is_available", lambda: True)
    monkeypatch.setattr(k, "display_release", lambda: calls.append("release"))
    _patch_device(monkeypatch, preset=PLAYCOVER_PRESET, prevent_sleep=True)
    control._release_playcover_keepawake()
    assert calls == ["release"]
    _patch_device(monkeypatch, preset=PLAYCOVER_PRESET, prevent_sleep=False)
    control._release_playcover_keepawake()
    assert calls == ["release"]
    _patch_device(monkeypatch, preset="manual.other", prevent_sleep=True)
    control._release_playcover_keepawake()
    assert calls == ["release"]


def test_build_passes_prevent_sleep_flag(monkeypatch):
    """设备按 profile 开关决定 launch/exit 是否挂放屏幕层防息屏。"""
    from types import SimpleNamespace

    from arknights_mower.utils.device.application import PlayCoverDeviceAdapter

    _patch_device(monkeypatch, preset="macos.playcover", prevent_sleep=False)
    adapter = PlayCoverDeviceAdapter()
    device = adapter._build(SimpleNamespace(adb="127.0.0.1:1717"))
    assert device._prevent_sleep is False
    _patch_device(monkeypatch, preset="macos.playcover", prevent_sleep=True)
    device = adapter._build(SimpleNamespace(adb="127.0.0.1:1717"))
    assert device._prevent_sleep is True


def test_create_control_acquires_process_screen_hold(monkeypatch):
    """PlayCover 会话建立且开启防休眠时，除系统层外还要取得全程防息屏并注册退出释放。"""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from arknights_mower.utils.device import application as app
    from arknights_mower.utils.device.endpoint_identity import PLAYCOVER_PRESET
    from arknights_mower.utils.device.playcover import keepawake as k
    from arknights_mower.utils.lifecycle import shutdown as sl

    calls = []
    monkeypatch.setattr(app, "DeviceControl", MagicMock())
    monkeypatch.setattr(
        "arknights_mower.utils.device.playcover.preflight.PlayCoverPreflight",
        MagicMock(),
    )
    monkeypatch.setattr(k, "system_hold", lambda: calls.append("system") or True)
    monkeypatch.setattr(k, "screen_hold", lambda: calls.append("screen") or True)
    registered = []
    monkeypatch.setattr(
        sl, "own", lambda name, fn, *a, **kw: registered.append(name)
    )
    monkeypatch.setattr(
        "arknights_mower.utils.config.conf",
        SimpleNamespace(
            device=SimpleNamespace(
                preset_id=PLAYCOVER_PRESET,
                playcover_prevent_sleep=True,
                playcover_content_rect=None,
            )
        ),
    )
    monkeypatch.delenv("MOWER_ANDROID", raising=False)

    app.create_device_control()

    assert calls == ["system", "screen"]
    assert "playcover_keepawake" in registered
    assert "playcover_screen" in registered


def test_create_control_skips_screen_hold_when_switch_off(monkeypatch):
    """关闭 playcover_prevent_sleep 时，全程层与系统层都不取得。"""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from arknights_mower.utils.device import application as app
    from arknights_mower.utils.device.endpoint_identity import PLAYCOVER_PRESET
    from arknights_mower.utils.device.playcover import keepawake as k
    from arknights_mower.utils.lifecycle import shutdown as sl

    calls = []
    monkeypatch.setattr(app, "DeviceControl", MagicMock())
    monkeypatch.setattr(
        "arknights_mower.utils.device.playcover.preflight.PlayCoverPreflight",
        MagicMock(),
    )
    monkeypatch.setattr(k, "system_hold", lambda: calls.append("system") or True)
    monkeypatch.setattr(k, "screen_hold", lambda: calls.append("screen") or True)
    monkeypatch.setattr(sl, "own", lambda *a, **kw: None)
    monkeypatch.setattr(
        "arknights_mower.utils.config.conf",
        SimpleNamespace(
            device=SimpleNamespace(
                preset_id=PLAYCOVER_PRESET,
                playcover_prevent_sleep=False,
                playcover_content_rect=None,
            )
        ),
    )
    monkeypatch.delenv("MOWER_ANDROID", raising=False)

    app.create_device_control()

    assert calls == []
