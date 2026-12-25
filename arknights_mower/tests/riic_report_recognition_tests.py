"""副手简报标题(208)走固定区域相关系数识别。

PlayCover 重采样帧上，标题横幅位置/尺寸都对，但像素级 cmatch 判假、灰度 ssim 落在
0.9 阈值下（模板本身没问题），旧 ``color`` 固定点匹配因此漏检，导致 208 识别不到、
信任轮换整晚报错重启。改走 ``template_matching`` 的固定区域 TM_CCOEFF_NORMED 相关系数。
"""

from unittest.mock import Mock

import cv2
import numpy as np

from arknights_mower.utils.image import loadres
from arknights_mower.utils.recognize import Recognizer

# 标题在 1920x1080 标准帧里的固定位置（见 recognize 内 template_matching 表）。
TITLE_ORIGIN = (1712, 25)


def _recognizer_with(frame: np.ndarray) -> Recognizer:
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))
    assert ok
    rec = Recognizer(Mock(), buf.tobytes())
    rec.update = lambda: None  # type: ignore[assignment]
    return rec


def _frame_with(res_name: str, origin: tuple[int, int]) -> np.ndarray:
    res = loadres(res_name)
    h, w, _ = res.shape
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    frame[origin[1] : origin[1] + h, origin[0] : origin[0] + w] = res
    return frame


def test_report_title_matches_via_pinned_correlation_region():
    rec = _recognizer_with(_frame_with("riic/report_title", TITLE_ORIGIN))
    assert rec.find("riic/report_title")


def test_report_title_survives_playcover_like_resampling():
    # 模拟重采样：缩放往返，改变像素但保留结构。旧 ssim/cmatch 会漏，相关系数仍命中。
    tpl = loadres("riic/report_title")
    h, w, _ = tpl.shape
    degraded = cv2.resize(cv2.resize(tpl, (int(w * 0.93), int(h * 0.93))), (w, h))
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    frame[
        TITLE_ORIGIN[1] : TITLE_ORIGIN[1] + h, TITLE_ORIGIN[0] : TITLE_ORIGIN[0] + w
    ] = degraded
    assert _recognizer_with(frame).find("riic/report_title")


def test_report_title_absent_on_assistant_entry_page():
    # 控制中枢助理入口在左下(39,560)，右上没有标题，report_title 不该误命中。
    frame = _frame_with("control_central_assistants", (39, 560))
    assert _recognizer_with(frame).find("riic/report_title") is None
