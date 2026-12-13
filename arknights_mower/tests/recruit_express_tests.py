"""一键 MAA 公招：按 MAA 复选框语义推导 select/confirm 并下发。"""

from unittest.mock import Mock


def test_maa_params_default_matches_maa_mapping():
    from arknights_mower.utils.config.conf import MaaRecruitExpressConf

    # 默认对齐 MAA 截图：自动确认 3、4 星 + 保留支援机械 + 刷新 + 加急。
    assert MaaRecruitExpressConf().maa_task_params()[0] == {
        "enable": True,
        "select": [4],
        "confirm": [3, 4],
        "times": 4,
        "expedite": True,
        "refresh": True,
        "preserve_tags": ["支援机械"],
    }


def test_confirm_level3_only_enters_confirm():
    from arknights_mower.utils.config.conf import MaaRecruitExpressConf

    params = MaaRecruitExpressConf(
        confirm_level3=True,
        confirm_level4=False,
        confirm_level5=False,
        confirm_level6=False,
        preserve_robot=False,
    ).maa_task_params()[0]
    # 3 星只进 confirm、不进 select（作为刷新目标）。
    assert params["select"] == []
    assert params["confirm"] == [3]
    assert "preserve_tags" not in params


def test_confirm_level5_and_6_enter_select_and_confirm():
    from arknights_mower.utils.config.conf import MaaRecruitExpressConf

    params = MaaRecruitExpressConf(
        confirm_level4=True,
        confirm_level5=True,
        confirm_level6=True,
        preserve_robot=False,
    ).maa_task_params()[0]
    assert params["select"] == [4, 5, 6]
    assert params["confirm"] == [3, 4, 5, 6]


def test_level3_time_740_and_first_tags():
    from arknights_mower.utils.config.conf import MaaRecruitExpressConf

    params = MaaRecruitExpressConf(
        level3_time_740=True,
        first_tags=["治疗", " 输出 ", ""],
    ).maa_task_params()[0]
    assert params["recruitment_time"] == {"3": 460}
    assert params["first_tags"] == ["治疗", "输出"]


def test_continue_normal_appends_second_plain_task():
    from arknights_mower.utils.config.conf import MaaRecruitExpressConf

    tasks = MaaRecruitExpressConf(
        expedite=True, continue_normal=True
    ).maa_task_params()
    assert len(tasks) == 2
    assert tasks[0]["expedite"] is True
    assert tasks[1]["expedite"] is False
    assert tasks[1]["times"] == 99


def test_continue_normal_ignored_without_expedite():
    from arknights_mower.utils.config.conf import MaaRecruitExpressConf

    tasks = MaaRecruitExpressConf(
        expedite=False, continue_normal=True
    ).maa_task_params()
    assert len(tasks) == 1
    assert tasks[0]["expedite"] is False


def test_times_field_rejects_zero():
    import pytest

    from arknights_mower.utils.config.conf import MaaRecruitExpressConf

    with pytest.raises(Exception):
        MaaRecruitExpressConf(times=0)


def test_run_single_dispatches_to_maa_plan_solver():
    from arknights_mower.solvers import manual_tasks
    from arknights_mower.utils.scheduler_task import TaskTypes

    scheduler = Mock()
    scheduler.maa_plan_solver.return_value = None
    manual_tasks._run_single(scheduler, TaskTypes.MAA_RECRUIT)
    # 不带 one_time，避免 5 分钟截断一长串加急招募。
    scheduler.maa_plan_solver.assert_called_once_with(["StartUp", "Recruit"], manual=True)


def test_append_maa_task_recruit_submits_express_params(monkeypatch):
    from arknights_mower.solvers.base_schedule import BaseSchedulerSolver
    from arknights_mower.utils import config
    from arknights_mower.utils.config.conf import MaaRecruitExpressConf

    monkeypatch.setattr(
        config.conf,
        "maa_recruit_express",
        MaaRecruitExpressConf(times=7, confirm_level5=True, confirm_level4=True),
    )
    recorder = Mock()
    instance = Mock()
    instance.MAA = recorder
    BaseSchedulerSolver.append_maa_task(instance, "Recruit")
    (name, params), _ = recorder.append_task.call_args
    assert name == "Recruit"
    assert params["times"] == 7
    assert params["select"] == [4, 5]
    assert params["confirm"] == [3, 4, 5]
    assert params["expedite"] is True
