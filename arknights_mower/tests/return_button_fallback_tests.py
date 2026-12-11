"""未知场景下返回键必须有兜底，否则连续 back 全是空操作。"""

from unittest.mock import Mock

from arknights_mower.utils.recognize import Scene
from arknights_mower.utils.solver import BaseSolver


def solver(scene):
    result = object.__new__(BaseSolver)
    result.tap_element = Mock(return_value=False)
    result.scene = Mock(return_value=scene)
    result.device = Mock()
    return result


def test_unknown_scene_falls_back_to_corner_tap():
    s = solver(Scene.UNKNOWN)

    s.tap_return_button()

    s.device.tap.assert_called_once_with(BaseSolver.RETURN_FALLBACK_POINT)


def test_unknown_scene_closes_confirm_dialog_before_corner_tap():
    s = solver(Scene.UNKNOWN)
    s.tap_element.side_effect = lambda name, **kwargs: name == "double_confirm/main"

    s.tap_return_button()

    s.device.tap.assert_not_called()


def test_known_scene_keeps_the_plain_warning():
    s = solver(Scene.INDEX)

    s.tap_return_button()

    s.device.tap.assert_not_called()


def test_matched_template_still_wins_over_the_fallback():
    s = solver(Scene.UNKNOWN)
    s.tap_element.side_effect = lambda name, **kwargs: name == "return"

    s.tap_return_button()

    s.device.tap.assert_not_called()
