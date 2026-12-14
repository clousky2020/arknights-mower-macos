"""用系统自带 ``caffeinate`` 防止 PlayCover 实例在操作期间息屏或整机睡眠。

PlayTools 截的是 PlayCover 窗口的实时渲染帧：显示器一旦因空闲睡眠，窗口就停止
渲染，截图变黑或永久超时（见 dual-instance-runbook 记录的僵尸态）。安卓模拟器走
虚拟显示、不受物理息屏影响，所以旧后端不需要这层，只有 PlayCover 后端需要。

三类 ``caffeinate`` 子进程，寿命不同：

- 系统层（``system_hold``）：``caffeinate -i -s -w <mower pid>``，随 Mower 进程常驻，
  阻止空闲整机睡眠，保证调度器在非操作期不被冻结、到点还能自己发起任务；``-w`` 让
  caffeinate 监视本进程，无论正常退出还是被强杀都自动结束，不留孤儿。它不阻止显示器
  睡眠。
- 屏幕层（``display_hold``）：``caffeinate -u -d -t <上限>``，随游戏的开合持有——
  ``PlayCoverDevice.launch()`` 成功后取得、``exit()``/``exit_after_task_stop()`` 关游戏后
  释放（``DeviceControl.run()`` 收尾另有一次兜底释放）。``-u`` 点亮已息屏的显示器、
  ``-d`` 在游戏开启期间阻止再次息屏、``-t`` 兜底防止进程泄漏后永久亮屏；游戏关闭后
  屏幕按系统空闲策略自然休眠，下个任务窗口再被 ``-u`` 点亮。
- 全程层（``screen_hold``）：``caffeinate -u -d -t <长上限>``，与屏幕层用不同键位、
  互不干扰，但**随 PlayCover 会话建立即取得、仅进程退出才释放**。用于 24 小时无人值守：
  任务间隙屏幕不再息屏，也就不会被"息屏后立即锁屏"打进 Catalyst 停渲染的僵尸态（见
  dual-instance-runbook 记录的夜间风暴）。它与屏幕层是两个独立断言，所以游戏 ``exit()``
  释放屏幕层时不会撤销全程层；``-w`` 绑定本进程，退出即回收、不留孤儿。

非 macOS 或 ``caffeinate`` 不存在时全部退化为空操作，绝不影响 ADB 后端分支。选择
caffeinate 而非直接调 IOPMAssertion，是因为在本机当前环境 ctypes 建电源断言会段错误，
而 caffeinate 是系统自带、可 ``pgrep`` 观测、长期实机验证可用的方案。
"""

import os
import shutil
import subprocess
import sys
from threading import Lock

from arknights_mower.utils.log import logger

__all__ = [
    "system_hold",
    "system_release",
    "display_hold",
    "display_release",
    "screen_hold",
    "screen_release",
    "is_available",
]

#: 操作窗口防息屏子进程的兜底寿命（秒）。``run()`` 结束会主动结束它，超时只是防止
#: 进程异常退出后 caffeinate 泄漏、屏幕永久亮着；取值需覆盖一次最长任务链。
_DISPLAY_MAX_SECONDS = 12 * 3600
#: 全程防息屏断言的兜底寿命（秒）。它随 PlayCover 会话常驻，真正的生命周期由 ``-w`` 绑定
#: 本进程保证（进程退出即回收）；此上限只防 -w 之外的极端泄漏，取值须覆盖长周期无人值守。
_PROCESS_SCREEN_MAX_SECONDS = 30 * 24 * 3600
#: 主动结束 caffeinate 时，SIGTERM 后等待退出的秒数，超时再 SIGKILL。
_TERMINATE_GRACE = 5.0

_lock = Lock()
_procs: dict[str, subprocess.Popen] = {}
#: ``_caffeinate`` 为 None 表示尚未解析；为 "" 表示已判定不可用；否则是命令路径。
_caffeinate: str | None = None


def _executable() -> str | None:
    """缓存解析 ``caffeinate`` 路径；非 macOS 或找不到时返回 ``None``。"""
    global _caffeinate
    if _caffeinate is None:
        if sys.platform != "darwin":
            _caffeinate = ""
        else:
            _caffeinate = shutil.which("caffeinate") or ""
    return _caffeinate or None


def is_available() -> bool:
    """本机是否能使用 caffeinate 防休眠（仅 macOS 且命令存在）。"""
    return _executable() is not None


def _spawn(key: str, args: list[str]) -> bool:
    """为 ``key`` 启动一个 caffeinate 子进程；已存活则幂等返回。"""
    with _lock:
        existing = _procs.get(key)
        if existing is not None and existing.poll() is None:
            return True
        executable = _executable()
        if executable is None:
            return False
        try:
            process = subprocess.Popen(
                [executable, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            logger.info("启动 caffeinate 失败，PlayCover 防休眠退化为空操作：%s", exc)
            return False
        _procs[key] = process
        return True


def _terminate(key: str) -> None:
    """结束 ``key`` 的 caffeinate 子进程；未持有时为空操作。"""
    with _lock:
        process = _procs.pop(key, None)
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(_TERMINATE_GRACE)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(_TERMINATE_GRACE)
        except subprocess.TimeoutExpired:
            logger.warning("caffeinate 子进程 %d 无法结束", process.pid)
    except OSError as exc:
        logger.warning("结束 caffeinate 子进程失败：%s", exc)


def system_hold() -> bool:
    """持有系统级防睡眠：阻止空闲整机睡眠，不阻止显示器睡眠。常驻使用。"""
    # -w 绑定本进程 pid：进程无论正常退出还是被强杀，caffeinate 都会随之结束。
    held = _spawn("system", ["-i", "-s", "-w", str(os.getpid())])
    if held:
        logger.info("已启动系统防睡眠（非操作期不会整机睡眠）")
    return held


def system_release() -> None:
    """结束系统级防睡眠子进程。"""
    _terminate("system")


def display_hold() -> bool:
    """游戏开启期防息屏：点亮显示器并阻止再次息屏。关游戏时应 ``display_release``。

    ``-w <本进程pid>`` 是硬保险：宿主即使被 SIGKILL、不走任何收尾回调，
    caffeinate 也会随之结束，不留孤儿（2026-12-12 实测旧接线被 kill 后确曾
    留下无人释放的显示断言）。
    """
    held = _spawn(
        "display",
        ["-u", "-d", "-t", str(_DISPLAY_MAX_SECONDS), "-w", str(os.getpid())],
    )
    if held:
        logger.info("游戏已开启：点亮并阻止显示器睡眠")
    return held


def display_release() -> None:
    """离开操作窗口：允许屏幕按空闲策略自然休眠。"""
    _terminate("display")


def screen_hold() -> bool:
    """全程防息屏：随 PlayCover 会话常驻，阻止空闲息屏（及随之而来的立即锁屏）。

    与 ``display_hold`` 用不同键位（``screen``），因此游戏 ``exit()`` 释放屏幕层时
    不会撤销这把全程断言；``-w`` 绑定本进程，mower 退出即自动回收，不留孤儿。
    """
    held = _spawn(
        "screen",
        ["-u", "-d", "-t", str(_PROCESS_SCREEN_MAX_SECONDS), "-w", str(os.getpid())],
    )
    if held:
        logger.info("PlayCover 全程防息屏已持有（mower 运行期间屏幕不会息屏/锁屏）")
    return held


def screen_release() -> None:
    """进程退出：释放全程防息屏断言，交还系统空闲策略。"""
    _terminate("screen")
