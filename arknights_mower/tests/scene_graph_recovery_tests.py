"""Scene transition failures recover the game without repeating device failures."""

from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arknights_mower.utils import config, graph
from arknights_mower.utils.config.conf import Conf
from arknights_mower.utils.csleep import MowerExit
from arknights_mower.utils.device import recovery
from arknights_mower.utils.device.adb_client.server import SharedADBError
from arknights_mower.utils.device.recovery import DeviceRecoveryError
from arknights_mower.utils.device.screenshot_backend import ScreenshotFailure
from arknights_mower.utils.device.touch_backend import TouchFailure
from arknights_mower.utils.recognize import RecognizeError
from arknights_mower.utils.scene import Scene


@pytest.fixture
def navigation(monkeypatch):
    solver = object.__new__(graph.SceneGraphSolver)
    state = {"scene": Scene.INFRA_MAIN, "attempts": 0}
    solver.scene = lambda: state["scene"]
    solver.sleep = Mock()
    solver.check_current_focus = Mock()
    solver.recog = SimpleNamespace(update=Mock())
    solver.device = SimpleNamespace(reconnect=Mock(), exit=Mock(), launch=Mock())
    routes = graph._SceneGraph()
    transition = Mock()
    routes.add_edge(Scene.INFRA_MAIN, Scene.INDEX, transition=transition, weight=1)
    monkeypatch.setattr(graph, "DG", routes)
    monkeypatch.setattr(graph, "logger", Mock())
    monkeypatch.setattr(graph, "csleep", Mock())
    monkeypatch.setattr(recovery, "csleep", Mock())
    monkeypatch.setattr(config, "stop_mower", Event())

    def fail(_):
        state["attempts"] += 1
        if state["attempts"] > 20:
            pytest.fail("Scene transition failures exceeded the navigation limit")
        raise RecognizeError("Game transition failed")

    transition.side_effect = fail
    return solver, state, transition


def test_equal_length_scene_paths_keep_existing_first_transitions():
    assert graph.DG.shortest_path(Scene.INDEX, Scene.NAVIGATION_BAR) == [
        Scene.INDEX,
        Scene.HEADHUNTING,
        Scene.NAVIGATION_BAR,
    ]
    assert graph.DG.shortest_path(Scene.CTRLCENTER_ASSISTANT, Scene.INDEX) == [
        Scene.CTRLCENTER_ASSISTANT,
        Scene.INFRA_MAIN,
        Scene.INDEX,
    ]


def test_credit_shop_from_base_opens_navigation_bar():
    assert graph.DG.shortest_path(Scene.INFRA_MAIN, Scene.SHOP_CREDIT) == [
        Scene.INFRA_MAIN,
        Scene.NAVIGATION_BAR,
        Scene.SHOP_OTHERS,
        Scene.SHOP_CREDIT,
    ]


def test_other_shop_from_credit_goes_back_first():
    assert graph.DG.shortest_path(Scene.SHOP_CREDIT, Scene.SHOP_OTHERS) == [
        Scene.SHOP_CREDIT,
        Scene.INDEX,
        Scene.SHOP_OTHERS,
    ]


def test_navigation_follows_the_lowest_total_weight(navigation):
    solver, state, transition = navigation
    first = Mock(side_effect=lambda _: state.update(scene=Scene.NAVIGATION_BAR))
    second = Mock(side_effect=lambda _: state.update(scene=Scene.INDEX))
    graph.DG.add_edge(Scene.INFRA_MAIN, Scene.INDEX, weight=3, transition=transition)
    graph.DG.add_edge(
        Scene.INFRA_MAIN, Scene.NAVIGATION_BAR, weight=1, transition=first
    )
    graph.DG.add_edge(Scene.NAVIGATION_BAR, Scene.INDEX, weight=1, transition=second)

    solver.scene_graph_navigation(Scene.INDEX)

    transition.assert_not_called()
    first.assert_called_once_with(solver)
    second.assert_called_once_with(solver)


def test_unreachable_scene_ends_navigation_without_game_recovery(navigation):
    solver, state, transition = navigation
    state["scene"] = Scene.INDEX

    solver.scene_graph_navigation(Scene.INFRA_MAIN)

    transition.assert_not_called()
    solver.device.reconnect.assert_not_called()
    solver.device.launch.assert_not_called()
    graph.logger.exception.assert_called_once()


def test_healthy_transport_still_restarts_a_stuck_game(navigation):
    solver, state, transition = navigation
    solver.device.launch.side_effect = lambda: state.update(scene=Scene.INDEX)

    solver.scene_graph_navigation(Scene.INDEX)

    assert transition.call_count == 7
    solver.device.reconnect.assert_called_once_with()
    solver.device.exit.assert_called_once_with()
    solver.device.launch.assert_called_once_with()
    solver.recog.update.assert_called()


def test_persistent_transition_failure_stops_after_one_game_restart(navigation):
    solver, _, transition = navigation

    with pytest.raises(RecognizeError, match="场景转移.*重启"):
        solver.scene_graph_navigation(Scene.INDEX)

    assert transition.call_count == 14
    solver.device.reconnect.assert_called_once_with()
    solver.device.exit.assert_called_once_with()
    solver.device.launch.assert_called_once_with()


@pytest.mark.parametrize(
    "failure",
    [MowerExit(), DeviceRecoveryError("exhausted"), SharedADBError("unavailable")],
)
def test_terminal_transition_failure_never_restarts_or_replays(navigation, failure):
    solver, _, transition = navigation
    transition.side_effect = failure

    with pytest.raises(type(failure)) as caught:
        solver.scene_graph_navigation(Scene.INDEX)

    assert caught.value is failure
    transition.assert_called_once_with(solver)
    solver.device.reconnect.assert_not_called()
    solver.device.exit.assert_not_called()
    solver.device.launch.assert_not_called()


def test_failed_device_recovery_does_not_restart_the_game(navigation):
    solver, _, transition = navigation
    failure = DeviceRecoveryError("bound target unavailable")
    solver.device.reconnect.side_effect = failure

    with pytest.raises(DeviceRecoveryError) as caught:
        solver.scene_graph_navigation(Scene.INDEX)

    assert caught.value is failure
    assert transition.call_count == 7
    solver.device.exit.assert_not_called()
    solver.device.launch.assert_not_called()


def test_transient_transition_failure_needs_no_game_restart(navigation):
    solver, state, transition = navigation

    def recover(_):
        state["attempts"] += 1
        if state["attempts"] == 1:
            raise RecognizeError("Temporary transition failure")
        state["scene"] = Scene.INDEX

    transition.side_effect = recover
    solver.scene_graph_navigation(Scene.INDEX)

    assert transition.call_count == 2
    solver.device.reconnect.assert_not_called()
    solver.device.exit.assert_not_called()
    solver.device.launch.assert_not_called()


def test_uncertain_navigation_refreshes_scene_without_replaying_old_edge(navigation):
    solver, state, _ = navigation
    state["scene"] = Scene.INDEX
    calls = []

    def index_to_infra(current):
        calls.append("old edge")
        state["scene"] = Scene.NAVIGATION_BAR
        raise TouchFailure(
            Conf().device, "windows", BrokenPipeError("unknown"), delivery_unknown=True
        )

    def nav_index(current):
        calls.append("new edge")
        state["scene"] = Scene.INFRA_MAIN

    graph.DG.add_edge(
        Scene.INDEX, Scene.INFRA_MAIN, transition=index_to_infra, weight=1
    )
    graph.DG.add_edge(
        Scene.NAVIGATION_BAR, Scene.INFRA_MAIN, transition=nav_index, weight=1
    )

    solver.scene_graph_navigation(Scene.INFRA_MAIN)

    assert calls == ["old edge", "new edge"]
    solver.sleep.assert_not_called()
    graph.csleep.assert_called_once_with(30)
    solver.device.reconnect.assert_called_once_with()
    assert solver.recog.update.call_count == 2
    solver.device.exit.assert_not_called()
    solver.device.launch.assert_not_called()


def test_uncertain_side_effect_edge_never_enters_navigation_retry(navigation):
    solver, state, _ = navigation
    state["scene"] = Scene.INFRA_ARRANGE_CONFIRM

    def infra_arrange_confirm(current):
        raise TouchFailure(
            Conf().device, "windows", BrokenPipeError("unknown"), delivery_unknown=True
        )

    graph.DG.add_edge(
        Scene.INFRA_ARRANGE_CONFIRM,
        Scene.INFRA_DETAILS,
        transition=infra_arrange_confirm,
        weight=1,
    )
    with pytest.raises(TouchFailure) as caught:
        solver.scene_graph_navigation(Scene.INFRA_DETAILS)

    assert caught.value.reconciliation == "task"
    solver.device.reconnect.assert_not_called()
    solver.device.exit.assert_not_called()


def test_failed_recovery_frame_keeps_original_navigation_stack(navigation):
    solver, state, _ = navigation
    state["scene"] = Scene.INDEX
    calls = []

    def index_to_infra(current):
        calls.append("old edge")
        state["scene"] = Scene.INFRA_MAIN
        raise TouchFailure(
            Conf().device, "windows", BrokenPipeError("unknown"), delivery_unknown=True
        )

    graph.DG.add_edge(
        Scene.INDEX, Scene.INFRA_MAIN, transition=index_to_infra, weight=1
    )
    solver.recog.update.side_effect = [
        ScreenshotFailure(Conf().device, "windows", TimeoutError("fresh frame")),
        None,
    ]

    solver.scene_graph_navigation(Scene.INFRA_MAIN)

    assert calls == ["old edge"]
    assert solver.device.reconnect.call_count == 2
    recovery.csleep.assert_called_once_with(30)
    solver.sleep.assert_not_called()


def test_alternating_unknown_flicker_resets_count_and_completes(navigation):
    # 复现 209 与 -1 交替的瞬时抖动：每读到一个非未知场景都应把 unknown 计数归零，
    # 使其永远停在“连续 1 次”而不累加到 try-back/abort。冷启动常落在好状态，
    # 因此用注入的坏序列逼出该路径，而不是指望实机复现。
    solver, state, _ = navigation
    graph.DG.add_edge(
        Scene.CTRLCENTER_ASSISTANT,
        Scene.RIIC_REPORT,
        transition=Mock(),
        weight=1,
    )
    script = iter(
        [
            Scene.CTRLCENTER_ASSISTANT,
            Scene.UNKNOWN,
            Scene.CTRLCENTER_ASSISTANT,
            Scene.UNKNOWN,
            Scene.CTRLCENTER_ASSISTANT,
            Scene.UNKNOWN,
            Scene.CTRLCENTER_ASSISTANT,
            Scene.UNKNOWN,
            Scene.CTRLCENTER_ASSISTANT,
            Scene.UNKNOWN,
            Scene.RIIC_REPORT,
        ]
    )
    solver.scene = lambda: next(script)
    solver.back = Mock()

    solver.scene_graph_navigation(Scene.RIIC_REPORT)

    solver.back.assert_not_called()


def _riic_stub_solver(monkeypatch, scene_after_tap):
    solver = object.__new__(graph.SceneGraphSolver)
    state = {"scene": Scene.CTRLCENTER_ASSISTANT, "taps": 0}
    solver.scene = lambda: state["scene"]
    solver.recog = SimpleNamespace(update=Mock())
    solver.sleep = Mock()

    def tap(*_a, **_k):
        state["taps"] += 1
        state["scene"] = scene_after_tap(state["taps"])

    solver.tap_element = Mock(side_effect=tap)
    solver.back = Mock(
        side_effect=lambda *a, **k: state.update(scene=Scene.CTRLCENTER_ASSISTANT)
    )
    monkeypatch.setattr(graph, "logger", Mock())
    return solver, state


def test_riic_edge_confirms_report_after_retrying_from_central(monkeypatch):
    # 首次点击误落到未知页，回到控制中枢后再点应确认进入副手简报(208)并正常返回。
    def scene_after_tap(taps):
        return Scene.RIIC_REPORT if taps >= 2 else Scene.UNKNOWN

    solver, state = _riic_stub_solver(monkeypatch, scene_after_tap)

    graph.riic(solver)

    assert state["scene"] == Scene.RIIC_REPORT
    assert solver.tap_element.call_count == 2
    assert solver.back.call_count == 1


def test_riic_edge_gives_up_after_bounded_retries(monkeypatch):
    # 持续误命中：riic 只在有限的 3 次尝试内重试，随后抛错交回导航层做有界退避/重启，
    # 既不把未知帧丢给导航层累加，也不会死循环。
    solver, state = _riic_stub_solver(monkeypatch, lambda taps: Scene.UNKNOWN)

    with pytest.raises(RecognizeError, match="副手简报"):
        graph.riic(solver)

    assert solver.tap_element.call_count == 3
    assert solver.back.call_count == 2


def test_riic_edge_recovers_via_control_central_when_back_lands_on_overview(
    monkeypatch,
):
    # 回归：真实返回路径里，从误落的设施详情页 back 只退到基建总览(201)，助理入口不在总览上、
    # tap 静默失败；若只靠 back+助理入口会每圈抛错、累加成整晚重启（实测连续 415 次）。riic
    # 必须再用 control_central 入口重进控制中枢(209)，才能确认进入副手简报(208)。
    solver = object.__new__(graph.SceneGraphSolver)
    state = {"scene": Scene.CTRLCENTER_ASSISTANT}
    solver.scene = lambda: state["scene"]
    solver.recog = SimpleNamespace(update=Mock())
    solver.sleep = Mock()
    calls = []

    def tap_element(name, *_a, **_k):
        calls.append(name)
        if (
            name == "control_central_assistants"
            and state["scene"] == Scene.CTRLCENTER_ASSISTANT
        ):
            # 助理入口存在才会跳转：首次误落相邻设施详情(-1)，重进 209 后再点才进简报
            entered = calls.count("control_central_assistants")
            state["scene"] = Scene.UNKNOWN if entered == 1 else Scene.RIIC_REPORT
        elif name == "control_central" and state["scene"] != Scene.CTRLCENTER_ASSISTANT:
            state["scene"] = Scene.CTRLCENTER_ASSISTANT

    solver.tap_element = Mock(side_effect=tap_element)
    # back 从设施详情页退到基建总览(201)，而非控制中枢
    solver.back = Mock(
        side_effect=lambda *_a, **_k: state.update(scene=Scene.INFRA_MAIN)
    )
    monkeypatch.setattr(graph, "logger", Mock())

    graph.riic(solver)

    assert state["scene"] == Scene.RIIC_REPORT
    assert "control_central" in calls  # 走了重进控制中枢的恢复路径
