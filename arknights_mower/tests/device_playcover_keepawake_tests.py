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
    monkeypatch.setattr(
        ka.subprocess, "Popen", lambda *a, **k: launched.append(a)
    )
    assert ka.is_available() is False
    assert ka.system_hold() is False
    assert ka.display_hold() is False
    assert launched == []  # 非 macOS 不启动任何进程


def test_missing_caffeinate_is_noop(monkeypatch):
    monkeypatch.setattr(ka.sys, "platform", "darwin")
    monkeypatch.setattr(ka.shutil, "which", lambda _name: None)
    launched = []
    monkeypatch.setattr(
        ka.subprocess, "Popen", lambda *a, **k: launched.append(a)
    )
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
    # -u 点亮、-d 防息屏、-t 兜底寿命
    assert argv == [
        "/usr/bin/caffeinate",
        "-u",
        "-d",
        "-t",
        str(ka._DISPLAY_MAX_SECONDS),
    ]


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
    assert ka._procs == {}


def test_second_hold_after_process_died_resawns(monkeypatch):
    launched = _fake_macos(monkeypatch)

    class DeadThenAlive(FakeProc):
        def poll(self):
            return 0  # 已退出

    monkeypatch.setattr(
        ka.subprocess,
        "Popen",
        lambda argv, **k: (launched.append((argv, k, DeadThenAlive())),
                           launched[-1][2])[1],
    )
    ka.system_hold()
    assert len(launched) == 1
    # 已存活的判断基于 poll；进程已退出时应重新拉起
    ka.system_hold()
    assert len(launched) == 2


# -- 接点判定：仅 PlayCover 预设 + 开关开启时才进入/退出操作窗口 ----------------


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
                preset_id=preset, playcover_prevent_sleep=prevent_sleep
            )
        ),
    )


def test_begin_end_for_playcover_with_switch(monkeypatch):
    from arknights_mower.utils.device.endpoint_identity import PLAYCOVER_PRESET
    from arknights_mower.utils.device.playcover import keepawake as k

    control = _make_control()
    calls = []
    _patch_device(
        monkeypatch, preset=PLAYCOVER_PRESET, prevent_sleep=True
    )
    monkeypatch.setattr(k, "is_available", lambda: True)
    monkeypatch.setattr(k, "display_hold", lambda: calls.append("hold") or True)
    monkeypatch.setattr(k, "display_release", lambda: calls.append("release"))
    assert control._begin_playcover_keepawake() is True
    assert calls == ["hold"]
    control._end_playcover_keepawake(True)
    assert calls == ["hold", "release"]


def test_begin_skipped_when_switch_off(monkeypatch):
    from arknights_mower.utils.device.endpoint_identity import PLAYCOVER_PRESET
    from arknights_mower.utils.device.playcover import keepawake as k

    control = _make_control()
    calls = []
    _patch_device(
        monkeypatch, preset=PLAYCOVER_PRESET, prevent_sleep=False
    )
    monkeypatch.setattr(k, "display_hold", lambda: calls.append("hold"))
    assert control._begin_playcover_keepawake() is False
    assert calls == []


def test_begin_skipped_for_non_playcover(monkeypatch):
    from arknights_mower.utils.device.playcover import keepawake as k

    control = _make_control()
    calls = []
    _patch_device(
        monkeypatch, preset="manual.other", prevent_sleep=True
    )
    monkeypatch.setattr(k, "display_hold", lambda: calls.append("hold"))
    assert control._begin_playcover_keepawake() is False
    assert calls == []


def test_end_with_flag_false_is_noop(monkeypatch):
    from arknights_mower.utils.device.playcover import keepawake as k

    control = _make_control()
    calls = []
    monkeypatch.setattr(k, "display_release", lambda: calls.append("release"))
    control._end_playcover_keepawake(False)
    assert calls == []
