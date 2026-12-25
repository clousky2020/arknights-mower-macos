"""公招时长滑条(one_hour)走固定区域相关系数，规避 PlayCover 特征匹配漏检。

``one_hour`` 是整条带刻度的长图，此前走默认特征匹配。PlayCover 重采样帧上特征点不稳，
时而匹配不到（``choose_time`` 的 ``tap_element`` 静默 no-op）、时而整体左移数百像素，
导致时长拨不动、连拨超时。改走 ``template_matching`` 固定区域 TM_CCOEFF_NORMED：稳定命中
真实滑条位置 (562,182)。
"""

from unittest.mock import Mock

import cv2
import numpy as np

from arknights_mower.utils.image import loadres
from arknights_mower.utils.recognize import Recognizer

SLIDER_ORIGIN = (562, 182)


def _recognizer_with(frame: np.ndarray) -> Recognizer:
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))
    assert ok
    rec = Recognizer(Mock(), buf.tobytes())
    rec.update = lambda: None  # type: ignore[assignment]
    return rec


def _frame_with_slider(tpl: np.ndarray) -> np.ndarray:
    h, w, _ = tpl.shape
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    frame[
        SLIDER_ORIGIN[1] : SLIDER_ORIGIN[1] + h, SLIDER_ORIGIN[0] : SLIDER_ORIGIN[0] + w
    ] = tpl
    return frame


def test_one_hour_returns_stable_rect_at_true_position():
    tpl = loadres("one_hour")
    found = _recognizer_with(_frame_with_slider(tpl)).find("one_hour")
    assert found is not None
    assert list(found[0]) == list(SLIDER_ORIGIN)


def test_one_hour_survives_playcover_like_resampling():
    tpl = loadres("one_hour")
    h, w, _ = tpl.shape
    degraded = cv2.resize(cv2.resize(tpl, (int(w * 0.94), int(h * 0.94))), (w, h))
    assert _recognizer_with(_frame_with_slider(degraded)).find("one_hour") is not None


def test_one_hour_absent_without_slider():
    assert (
        _recognizer_with(np.zeros((1080, 1920, 3), dtype=np.uint8)).find("one_hour")
        is None
    )
