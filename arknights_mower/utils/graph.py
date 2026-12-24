import functools
from collections.abc import Callable
from heapq import heappop, heappush
from itertools import count

from arknights_mower.utils.csleep import MowerExit, csleep
from arknights_mower.utils.device.adb_client.server import SharedADBError
from arknights_mower.utils.device.application import RECOVERABLE_DEVICE_ERRORS
from arknights_mower.utils.device.io_budget import io_timeout
from arknights_mower.utils.device.recovery import (
    DeviceRecoveryError,
    input_reconciliation_scope,
    wait_for_recovery,
)
from arknights_mower.utils.device.touch_backend import TouchFailure
from arknights_mower.utils.log import logger
from arknights_mower.utils.recognize import RecognizeError
from arknights_mower.utils.scene import Scene, SceneComment
from arknights_mower.utils.scene_recovery import (
    SceneRecoveryExhausted,
    check_scene_restart_available,
    claim_scene_restart,
)
from arknights_mower.utils.solver import (
    AVD_LOGIN_QUICKLY_TAP,
    AVD_LOGIN_START_TAP,
    BaseSolver,
    StrategyError,
)


class _SceneGraph:
    def __init__(self):
        self._outgoing = {}
        self._incoming = {}

    def __contains__(self, scene):
        return scene in self._outgoing

    def add_edge(self, source, target, *, weight, transition):
        if weight < 0:
            raise ValueError("场景转移权重不能为负数")
        edge = weight, transition
        self._outgoing.setdefault(source, {})[target] = edge
        self._outgoing.setdefault(target, {})
        self._incoming.setdefault(target, {})[source] = edge
        self._incoming.setdefault(source, {})

    def transition(self, source, target):
        return self._outgoing[source][target][1]

    def shortest_path(self, source, target):
        if source == target:
            return [source]

        sequence = count()
        ends = source, target
        queues = tuple([(0, next(sequence), scene)] for scene in ends)
        routes = tuple({scene: (0, [scene])} for scene in ends)
        settled = set(), set()
        neighbors = self._outgoing, self._incoming
        best_cost = float("inf")
        best_path = None
        direction, reverse = 1, 0

        # Alternate search directions and keep the first equally short path.
        while queues[0] and queues[1]:
            direction, reverse = reverse, direction
            cost, _, scene = heappop(queues[direction])
            if scene in settled[direction]:
                continue
            if scene in settled[reverse]:
                return best_path
            settled[direction].add(scene)

            for neighbor, (weight, _) in neighbors[direction][scene].items():
                next_cost = cost + weight
                previous = routes[direction].get(neighbor)
                if previous is not None and previous[0] <= next_cost:
                    continue
                trail = routes[direction][scene][1] + [neighbor]
                routes[direction][neighbor] = next_cost, trail
                heappush(queues[direction], (next_cost, next(sequence), neighbor))

                match = routes[reverse].get(neighbor)
                if match is not None and next_cost + match[0] < best_cost:
                    best_cost = next_cost + match[0]
                    forward_path = routes[0][neighbor][1]
                    backward_path = routes[1][neighbor][1]
                    best_path = forward_path + list(reversed(backward_path[:-1]))

        raise ValueError(f"No path between {source} and {target}.")


DG = _SceneGraph()
SCENE_RECONCILABLE_TRANSITIONS = frozenset(
    {
        "back_to_index",
        "index_to_infra",
        "index_to_friend",
        "index_to_mission",
        "index_to_recruit",
        "index_to_shop",
        "index_to_terminal",
        "index_to_depot",
        "index_to_mail",
        "index_nav",
        "nav_mission",
        "nav_index",
        "nav_terminal",
        "nav_recruit",
        "nav_shop",
        "nav_friend",
        "mission_to_weekly",
        "mission_trainee_to_daily",
        "shop_to_credit",
        "shop_confirm",
        "friend_list",
        "business_card",
        "infra_back",
        "riic_back",
        "riic",
        "control_central",
        "recruit_back",
    }
)


def edge(v_from: int, v_to: int, interval: int = 1):
    def decorator(func):
        DG.add_edge(v_from, v_to, weight=interval, transition=func)

        @functools.wraps(func)
        def wrapper(*args, **kw):
            return func(*args, **kw)

        return wrapper

    return decorator


# 首页


@edge(Scene.INFRA_MAIN, Scene.INDEX)
@edge(Scene.MISSION_DAILY, Scene.INDEX)
@edge(Scene.MISSION_WEEKLY, Scene.INDEX)
@edge(Scene.MISSION_TRAINEE, Scene.INDEX)
@edge(Scene.BUSINESS_CARD, Scene.INDEX)
@edge(Scene.FRIEND_LIST, Scene.INDEX)
@edge(Scene.RECRUIT_MAIN, Scene.INDEX)
@edge(Scene.SHOP_OTHERS, Scene.INDEX)
@edge(Scene.SHOP_CREDIT, Scene.INDEX)
@edge(Scene.TERMINAL_MAIN, Scene.INDEX)
@edge(Scene.TERMINAL_MAIN_THEME, Scene.INDEX)
@edge(Scene.TERMINAL_EPISODE, Scene.INDEX)
@edge(Scene.TERMINAL_COLLECTION, Scene.INDEX)
@edge(Scene.TERMINAL_REGULAR, Scene.INDEX)
@edge(Scene.TERMINAL_LONGTERM, Scene.INDEX)
@edge(Scene.DEPOT, Scene.INDEX)
@edge(Scene.HEADHUNTING, Scene.INDEX)
@edge(Scene.MAIL, Scene.INDEX)
def back_to_index(solver: BaseSolver):
    solver.back()


@edge(Scene.LEAVE_INFRASTRUCTURE, Scene.INDEX)
def leave_infrastructure(solver: BaseSolver):
    solver.tap_element("double_confirm/main", x_rate=1)


@edge(Scene.DOWNLOAD_VOICE_RESOURCES, Scene.INDEX)
def dont_download_voice(solver: BaseSolver):
    solver.tap_element("double_confirm/main", x_rate=0)


@edge(Scene.LOGIN_QUICKLY, Scene.INDEX)
def login_quickly(solver: BaseSolver):
    if solver.device.is_avd_like:
        # AVD 登录阶段强制 input tap（scrcpy 触控注入可能失效），与 solver.login 行为一致；
        # 登录成功（已抵达 INDEX）后重启 scrcpy 并恢复主通道。
        solver.device.force_input_tap = True
        solver.device.tap(AVD_LOGIN_QUICKLY_TAP)
        solver.sleep(3)
        scrcpy = solver.device.control.scrcpy
        if scrcpy:
            try:
                scrcpy.stop()
                scrcpy.start()
                solver.device.force_input_tap = False
            except Exception as e:
                logger.error(f"scrcpy-server 重新初始化失败: {e}")
                raise StrategyError("scrcpy-server 重新初始化失败") from e
    else:
        solver.tap_element("login_awake")


@edge(Scene.LOGIN_CAPTCHA, Scene.INDEX)
def login_captcha(solver: BaseSolver):
    solver.solve_captcha()
    solver.sleep(5)
    if solver.device.is_avd_like and solver.device.control.scrcpy:
        solver.device.force_input_tap = True
        scrcpy = solver.device.control.scrcpy
        try:
            scrcpy.stop()
            scrcpy.start()
            solver.device.force_input_tap = False
        except Exception as e:
            logger.error(f"scrcpy-server 重新初始化失败: {e}")
            raise StrategyError("scrcpy-server 重新初始化失败") from e


@edge(Scene.LOGIN_BILIBILI, Scene.INDEX)
@edge(Scene.LOGIN_BILIBILI_PRIVACY, Scene.INDEX)
def login_bilibili(solver: BaseSolver):
    solver.bilibili()
    if solver.device.is_avd_like and solver.device.control.scrcpy:
        solver.device.force_input_tap = True
        scrcpy = solver.device.control.scrcpy
        try:
            scrcpy.stop()
            scrcpy.start()
            solver.device.force_input_tap = False
        except Exception as e:
            logger.error(f"scrcpy-server 重新初始化失败: {e}")
            raise StrategyError("scrcpy-server 重新初始化失败") from e


@edge(Scene.EXIT_GAME, Scene.INDEX)
def exit_cancel(solver: BaseSolver):
    solver.tap_element("double_confirm/main", x_rate=0)


@edge(Scene.MATERIEL, Scene.INDEX)
def materiel(solver: BaseSolver):
    solver.tap((960, 960))


@edge(Scene.ANNOUNCEMENT, Scene.INDEX)
def announcement(solver: BaseSolver):
    solver.tap(solver.recog.check_announcement())


@edge(Scene.AGREEMENT_UPDATE, Scene.INDEX)
def agreement(solver: BaseSolver):
    if pos := solver.find("read_and_agree"):
        solver.tap(pos)
    else:
        solver.tap((791, 728))
        solver.tap((959, 828))


@edge(Scene.INDEX, Scene.INFRA_MAIN)
def index_to_infra(solver: BaseSolver):
    solver.tap_index_element("infrastructure")


@edge(Scene.INDEX, Scene.BUSINESS_CARD)
def index_to_friend(solver: BaseSolver):
    solver.tap_index_element("friend")


@edge(Scene.INDEX, Scene.MISSION_DAILY)
def index_to_mission(solver: BaseSolver):
    solver.tap_index_element("mission")


@edge(Scene.INDEX, Scene.RECRUIT_MAIN)
def index_to_recruit(solver: BaseSolver):
    solver.tap_index_element("recruit")


@edge(Scene.INDEX, Scene.SHOP_OTHERS)
def index_to_shop(solver: BaseSolver):
    solver.tap_index_element("shop")


@edge(Scene.INDEX, Scene.TERMINAL_MAIN)
def index_to_terminal(solver: BaseSolver):
    solver.tap_index_element("terminal")


@edge(Scene.INDEX, Scene.DEPOT)
def index_to_depot(solver: BaseSolver):
    solver.tap_index_element("warehouse")


@edge(Scene.INDEX, Scene.MAIL)
def index_to_mail(solver: BaseSolver):
    solver.tap_index_element("mail")


@edge(Scene.INDEX, Scene.HEADHUNTING)
def index_to_headhunting(solver: BaseSolver):
    solver.tap_index_element("headhunting")


# 导航栏


@edge(Scene.INFRA_MAIN, Scene.NAVIGATION_BAR)
@edge(Scene.RECRUIT_MAIN, Scene.NAVIGATION_BAR)
@edge(Scene.RECRUIT_TAGS, Scene.NAVIGATION_BAR)
@edge(Scene.MISSION_DAILY, Scene.NAVIGATION_BAR)
@edge(Scene.MISSION_WEEKLY, Scene.NAVIGATION_BAR)
@edge(Scene.MISSION_TRAINEE, Scene.NAVIGATION_BAR)
@edge(Scene.BUSINESS_CARD, Scene.NAVIGATION_BAR)
@edge(Scene.FRIEND_LIST, Scene.NAVIGATION_BAR)
@edge(Scene.SHOP_OTHERS, Scene.NAVIGATION_BAR)
# 信用兑换处的导航栏选中商店会停在原页，切换商店页时优先返回。
@edge(Scene.SHOP_CREDIT, Scene.NAVIGATION_BAR, interval=2)
@edge(Scene.TERMINAL_MAIN, Scene.NAVIGATION_BAR)
@edge(Scene.TERMINAL_MAIN_THEME, Scene.NAVIGATION_BAR)
@edge(Scene.TERMINAL_EPISODE, Scene.NAVIGATION_BAR)
@edge(Scene.TERMINAL_COLLECTION, Scene.NAVIGATION_BAR)
@edge(Scene.TERMINAL_REGULAR, Scene.NAVIGATION_BAR)
@edge(Scene.TERMINAL_LONGTERM, Scene.NAVIGATION_BAR)
@edge(Scene.TERMINAL_PERIODIC, Scene.NAVIGATION_BAR)
@edge(Scene.OPERATOR_CHOOSE_LEVEL, Scene.NAVIGATION_BAR)
@edge(Scene.OPERATOR_BEFORE, Scene.NAVIGATION_BAR)
@edge(Scene.OPERATOR_SELECT, Scene.NAVIGATION_BAR)
@edge(Scene.OPERATOR_SUPPORT, Scene.NAVIGATION_BAR)
@edge(Scene.INFRA_TODOLIST, Scene.NAVIGATION_BAR)
@edge(Scene.INFRA_CONFIDENTIAL, Scene.NAVIGATION_BAR)
@edge(Scene.INFRA_ARRANGE, Scene.NAVIGATION_BAR)
@edge(Scene.INFRA_DETAILS, Scene.NAVIGATION_BAR)
@edge(Scene.CTRLCENTER_ASSISTANT, Scene.NAVIGATION_BAR)
@edge(Scene.CLUE_DAILY, Scene.NAVIGATION_BAR)
@edge(Scene.CLUE_RECEIVE, Scene.NAVIGATION_BAR)
@edge(Scene.CLUE_PLACE, Scene.NAVIGATION_BAR)
@edge(Scene.ORDER_LIST, Scene.NAVIGATION_BAR)
@edge(Scene.FACTORY_ROOMS, Scene.NAVIGATION_BAR)
@edge(Scene.OPERATOR_ELIMINATE, Scene.NAVIGATION_BAR)
@edge(Scene.DEPOT, Scene.NAVIGATION_BAR)
@edge(Scene.FRIEND_VISITING, Scene.NAVIGATION_BAR)
@edge(Scene.HEADHUNTING, Scene.NAVIGATION_BAR)
def index_nav(solver: BaseSolver):
    solver.tap_element("nav_button")


# 不加从导航栏到基建首页的边，防止在基建内循环


@edge(Scene.NAVIGATION_BAR, Scene.MISSION_DAILY)
def nav_mission(solver: BaseSolver):
    solver.tap_nav_element("mission")


@edge(Scene.NAVIGATION_BAR, Scene.INDEX)
def nav_index(solver: BaseSolver):
    solver.tap_nav_element("index")


@edge(Scene.NAVIGATION_BAR, Scene.TERMINAL_MAIN)
def nav_terminal(solver: BaseSolver):
    solver.tap_nav_element("terminal")


@edge(Scene.NAVIGATION_BAR, Scene.RECRUIT_MAIN)
def nav_recruit(solver: BaseSolver):
    solver.tap_nav_element("recruit")


# 从基建通过导航栏进店，返回时可以直接回到基建。
@edge(Scene.NAVIGATION_BAR, Scene.SHOP_OTHERS, interval=0)
def nav_shop(solver: BaseSolver):
    solver.tap_nav_element("shop")


@edge(Scene.NAVIGATION_BAR, Scene.HEADHUNTING)
def nav_headhunting(solver: BaseSolver):
    solver.tap_nav_element("headhunting")


@edge(Scene.NAVIGATION_BAR, Scene.BUSINESS_CARD)
def nav_friend(solver: BaseSolver):
    solver.tap_nav_element("friend")


# 任务


@edge(Scene.MISSION_DAILY, Scene.MISSION_WEEKLY)
@edge(Scene.MISSION_TRAINEE, Scene.MISSION_WEEKLY)
def mission_to_weekly(solver: BaseSolver):
    solver.tap_element("mission_weekly")


@edge(Scene.MISSION_TRAINEE, Scene.MISSION_DAILY)
def mission_trainee_to_daily(solver: BaseSolver):
    solver.tap_element("mission_daily")


# 商店


@edge(Scene.SHOP_OTHERS, Scene.SHOP_CREDIT)
def shop_to_credit(solver: BaseSolver):
    solver.tap_element("shop_credit_2")


@edge(Scene.SHOP_CREDIT_CONFIRM, Scene.SHOP_CREDIT)
def shop_confirm(solver: BaseSolver):
    solver.back()


# 好友


@edge(Scene.BUSINESS_CARD, Scene.FRIEND_LIST)
def friend_list(solver: BaseSolver):
    solver.tap((194, 333))


@edge(Scene.FRIEND_LIST, Scene.BUSINESS_CARD)
def business_card(solver: BaseSolver):
    solver.tap((188, 198))


@edge(Scene.FRIEND_VISITING, Scene.BACK_TO_FRIEND_LIST)
def friend_visiting_back(solver: BaseSolver):
    solver.back()


@edge(Scene.BACK_TO_FRIEND_LIST, Scene.BUSINESS_CARD)
def back_to_friend_confirm(solver: BaseSolver):
    solver.tap_element("double_confirm/main", x_rate=1)


# 作战


@edge(Scene.TERMINAL_MAIN, Scene.TERMINAL_MAIN_THEME)
@edge(Scene.TERMINAL_COLLECTION, Scene.TERMINAL_MAIN_THEME)
@edge(Scene.TERMINAL_REGULAR, Scene.TERMINAL_MAIN_THEME)
@edge(Scene.TERMINAL_LONGTERM, Scene.TERMINAL_MAIN_THEME)
@edge(Scene.TERMINAL_PERIODIC, Scene.TERMINAL_MAIN_THEME)
def terminal_to_main_theme(solver: BaseSolver):
    solver.tap_terminal_button("main_theme")


@edge(Scene.OPERATOR_RECOVER_POTION, Scene.OPERATOR_BEFORE)
@edge(Scene.OPERATOR_RECOVER_ORIGINITE, Scene.OPERATOR_BEFORE)
@edge(Scene.OPERATOR_BEFORE, Scene.OPERATOR_CHOOSE_LEVEL)
@edge(Scene.OPERATOR_CHOOSE_LEVEL, Scene.TERMINAL_MAIN_THEME)
@edge(Scene.OPERATOR_CHOOSE_LEVEL, Scene.TERMINAL_COLLECTION)
@edge(Scene.OPERATOR_SUPPORT, Scene.OPERATOR_SELECT)
@edge(Scene.OPERATOR_STRANGER_SUPPORT, Scene.OPERATOR_SUPPORT)
@edge(Scene.OPERATOR_ELIMINATE_AGENCY, Scene.OPERATOR_ELIMINATE)
def operation_back(solver: BaseSolver):
    solver.back()


@edge(Scene.OPERATOR_GIVEUP, Scene.OPERATOR_FAILED)
def operation_give_up(solver: BaseSolver):
    solver.tap_element("double_confirm/main", x_rate=1)


@edge(Scene.OPERATOR_FINISH, Scene.OPERATOR_BEFORE)
@edge(Scene.OPERATOR_FAILED, Scene.OPERATOR_BEFORE)
def operation_finish(solver: BaseSolver):
    solver.tap((310, 330))


@edge(Scene.UPGRADE, Scene.OPERATOR_FINISH)
def upgrade(solver: BaseSolver):
    solver.tap((960, 540))


# 基建


@edge(Scene.CLUE_ACCESS_RECORD, Scene.CLUE_MESSAGE_BOARD)
def clue_access_record(solver: BaseSolver):
    return solver.dismiss_clue_access_record()


@edge(Scene.INFRA_TODOLIST, Scene.INFRA_MAIN)
def todo_complete(solver: BaseSolver):
    solver.tap((1840, 140))


@edge(Scene.INFRA_CONFIDENTIAL, Scene.INFRA_MAIN)
@edge(Scene.INFRA_ARRANGE, Scene.INFRA_MAIN)
@edge(Scene.INFRA_DETAILS, Scene.INFRA_MAIN)
@edge(Scene.CTRLCENTER_ASSISTANT, Scene.INFRA_MAIN)
@edge(Scene.RIIC_OPERATOR_SELECT, Scene.INFRA_DETAILS)
@edge(Scene.CLUE_DAILY, Scene.INFRA_CONFIDENTIAL)
@edge(Scene.CLUE_RECEIVE, Scene.INFRA_CONFIDENTIAL)
@edge(Scene.CLUE_GIVE_AWAY, Scene.INFRA_CONFIDENTIAL)
@edge(Scene.CLUE_SUMMARY, Scene.INFRA_CONFIDENTIAL)
@edge(Scene.CLUE_PLACE, Scene.INFRA_CONFIDENTIAL)
@edge(Scene.CLUE_MESSAGE_BOARD, Scene.INFRA_DETAILS)
@edge(Scene.INFRA_ARRANGE_ORDER, Scene.INFRA_DETAILS)
@edge(Scene.ORDER_LIST, Scene.INFRA_DETAILS)
@edge(Scene.FACTORY_ROOMS, Scene.INFRA_DETAILS)
@edge(Scene.MANUFACTURE_PRODUCT_SELECT, Scene.FACTORY_ROOMS)
@edge(Scene.MANUFACTURE_PRODUCT_CHANGE_CONFIRM, Scene.FACTORY_ROOMS)
@edge(Scene.TRADE_STRATEGY_SELECT, Scene.ORDER_LIST)
@edge(Scene.DRONE_ACCELERATE, Scene.ORDER_LIST)
@edge(Scene.FACTORY_FORMULA, Scene.FACTORY_DASHBOARD)
@edge(Scene.FACTORY_DASHBOARD, Scene.FACTORY_ROOM)
@edge(Scene.FACTORY_ROOM, Scene.INFRA_MAIN)
def infra_back(solver: BaseSolver):
    solver.back()


@edge(Scene.INFRA_ARRANGE_CONFIRM, Scene.INFRA_DETAILS)
def infra_arrange_confirm(solver: BaseSolver):
    solver.tap((1452, 1029))


@edge(Scene.RIIC_REPORT, Scene.CTRLCENTER_ASSISTANT)
def riic_back(solver: BaseSolver):
    solver.tap((30, 55))


@edge(Scene.CTRLCENTER_ASSISTANT, Scene.RIIC_REPORT)
def riic(solver: BaseSolver):
    # 副手简报(208)与控制中枢(209)各只靠单一小区域模板锚定，点 `control_central_assistants`
    # 可能误落在相邻设施详情页（实测 abort 截图即停在贸易站详情页）而读到 -1。这里做
    # “确认进入”校验：点击后轮询是否真的到达 208；未到达则回到控制中枢(209)重试。
    # 起点校正要贴合真实返回路径：从设施详情 back 只会退到基建总览(201)而非 209，而助理入口
    # 在总览上并不存在，`tap_element` 找不到元素会静默返回 False——旧实现直接退完再点助理，
    # 于是永远停在总览、每圈抛错累加成 abort+整晚重启（实测连续 415 次）。退到总览后必须先用
    # `control_central` 入口重进 209，再点助理。多次仍失败才抛错，交回导航层有界退避/重启。
    for _ in range(3):
        solver.recog.update()
        # 起点校正：不在控制中枢就先退回，若退到总览则经 control_central 重进 209
        if solver.scene() != Scene.CTRLCENTER_ASSISTANT:
            solver.back()
            solver.recog.update()
            if solver.scene() != Scene.CTRLCENTER_ASSISTANT:
                solver.tap_element("control_central")
                solver.recog.update()
        solver.tap_element("control_central_assistants")
        # 确认进入副手简报(208)：轮询给页面加载时间
        for _ in range(5):
            solver.sleep(0.3)
            solver.recog.update()
            reached = solver.scene()
            if reached == Scene.RIIC_REPORT:
                return
            if reached != Scene.UNKNOWN:
                # 回到 209 说明点击没生效，或落到其它非简报页，退出本轮重试
                break
    logger.warning("riic: 多次尝试仍未确认进入副手简报(208)")
    raise RecognizeError("进入副手简报(208)确认失败，回控制中枢重试后仍未成功")


@edge(Scene.INFRA_MAIN, Scene.CTRLCENTER_ASSISTANT)
def control_central(solver: BaseSolver):
    solver.tap_element("control_central")


# 公招


@edge(Scene.RECRUIT_AGENT, Scene.RECRUIT_MAIN)
def recruit_result(solver: BaseSolver):
    solver.tap((960, 540))


@edge(Scene.REFRESH_TAGS, Scene.RECRUIT_TAGS)
def refresh_cancel(solver: BaseSolver):
    solver.tap_element("double_confirm/main", x_rate=0)


@edge(Scene.RECRUIT_TAGS, Scene.RECRUIT_MAIN)
def recruit_back(solver: BaseSolver):
    solver.back()


@edge(Scene.SKIP, Scene.RECRUIT_AGENT)
def skip(solver: BaseSolver):
    solver.tap_element("skip")


# 其它场景


@edge(Scene.UNDEFINED, Scene.INDEX)
def get_scene(solver: BaseSolver):
    solver.scene()


@edge(Scene.LOGIN_START, Scene.LOGIN_QUICKLY)
def login_start(solver: BaseSolver):
    if solver.device.is_avd_like:
        # AVD 登录阶段强制 input tap（scrcpy 触控注入可能失效），与 solver.login 行为一致
        solver.device.force_input_tap = True
        solver.device.tap(AVD_LOGIN_START_TAP)
        solver.sleep(3)
    else:
        solver.tap((665, 741))


@edge(Scene.CONFIRM, Scene.LOGIN_START)
def confirm(solver: BaseSolver):
    solver.tap_element("confirm")


@edge(Scene.NETWORK_CHECK, Scene.LOGIN_START)
def network_check_cancel(solver: BaseSolver):
    solver.tap_element("confirm")


class SceneGraphSolver(BaseSolver):
    def scene_graph_navigation(
        self,
        scene: int,
        *,
        restart_on_unknown=False,
        stop_when: Callable[[int], bool] | None = None,
    ):
        if scene not in DG:
            logger.error(f"{SceneComment[scene]}不在场景图中")
            return

        error_count = 0
        game_restarted = False

        unknown_count = 0
        cancelled_login_attempts = 0
        access_record_dismissed = False
        while (current := self.scene()) != scene:
            if (
                current != Scene.CLUE_ACCESS_RECORD
                and current not in self.waiting_scene
            ):
                self._clue_access_record_exhausted = False
            # unknown 计数改为“连续”计数：只要这一圈读到了非未知场景就归零，
            # 使 209/208 与 -1 交替的瞬时抖动不会跨多次成功读取累加到退避阈值。
            if current != Scene.UNKNOWN:
                unknown_count = 0
            if current == Scene.CLUE_ACCESS_RECORD:
                if access_record_dismissed:
                    self._clue_access_record_exhausted = True
                    logger.warning(
                        "访问记录关闭后再次出现，结束本次导航",
                        extra={"archive_screenshots": True},
                    )
                    return
                access_record_dismissed = True
            if current == Scene.LOGIN_CANCELLED:
                cancelled_login_attempts += 1
                self.retry_cancelled_login(cancelled_login_attempts)
                continue
            if current in self.waiting_scene and current != Scene.UNKNOWN:
                self.waiting_solver()
                continue

            if current not in DG:
                logger.debug(f"{SceneComment[current]}不在场景图中")
                unknown_count += 1
                if unknown_count <= 3:
                    self.sleep()
                elif unknown_count <= 6:
                    logger.info(
                        f"scene_graph_navigation unknown scene={current}, try back retry={unknown_count}"
                    )
                    self.back()
                    self.sleep(0.5)
                elif (
                    restart_on_unknown
                    and current == Scene.UNKNOWN
                    and not game_restarted
                ):
                    claim_scene_restart()
                    logger.warning("启动导航无法识别当前场景，退出游戏重进")
                    self.restart_game()
                    game_restarted = True
                    unknown_count = 0
                else:
                    logger.warning(
                        f"scene_graph_navigation abort: unknown scene persists current={current} target={scene}"
                    )
                    return
                continue

            if stop_when is not None and stop_when(current):
                return

            try:
                sp = DG.shortest_path(current, scene)
            except Exception as e:
                # 纯图计算错误（如无路径），与设备无关：不重启模拟器，放弃本次导航
                logger.exception(f"场景图路径计算异常：{e}")
                return

            logger.debug(sp)

            next_scene = sp[1]
            transition = DG.transition(current, next_scene)

            try:
                mode = (
                    "scene"
                    if getattr(transition, "__name__", "")
                    in SCENE_RECONCILABLE_TRANSITIONS
                    else "task"
                )
                with input_reconciliation_scope(mode):
                    completed = transition(self)
                    if current == Scene.CLUE_ACCESS_RECORD and completed is False:
                        return
                error_count = 0
            except TouchFailure as exc:
                if exc.reconciliation != "scene" or exc.cleanup_failed:
                    raise

                def resume_navigation():
                    self.device.reconnect()
                    self.recog.update()

                csleep(io_timeout(30))
                wait_for_recovery(
                    resume_navigation, retry_errors=RECOVERABLE_DEVICE_ERRORS
                )
                continue
            except (
                MowerExit,
                DeviceRecoveryError,
                SharedADBError,
                SceneRecoveryExhausted,
            ):
                raise
            except Exception as e:
                logger.exception(f"场景转移异常：{e}")
                if error_count <= 5:
                    self.sleep()
                    error_count += 1
                    continue
                check_scene_restart_available()
                if game_restarted:
                    raise RecognizeError("场景转移在游戏重启后仍持续失败") from e
                self.device.reconnect()
                claim_scene_restart()
                self.restart_game()
                game_restarted = True
                error_count = 0
            # 每圈强制清场景缓存：转移静默失败（如 tap_element 找不到元素直接返回
            # False）时缓存不失效，get_scene 一直返回陈旧场景导致死循环刷日志
            self.recog.update()

    def back_to_index(self):
        logger.info("场景图导航：back_to_index")
        self.scene_graph_navigation(Scene.INDEX)

    def back_to_infrastructure(self):
        logger.info("场景图导航：back_to_infrastructure")
        if self.scene() == Scene.INFRA_MAIN:
            return
        self.scene_graph_navigation(Scene.INFRA_MAIN)
