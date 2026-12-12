# Mower 多实例运行档案（PlayCover ×2 + AVD ×1）

> 更新：2026-12-12。记录各实例的区分方式、部署布局、启停命令、PlayCover 关键事实与修复历史，供后续会话快速接上下文。

## 一、代码源与部署布局

**单代码源**：所有实例共用主检出 `/Users/mac/software_project/arknights-mower`（分支 `mac-avd`）。原账号 2 的 worktree `.agents/worktrees/dsh-ef5479f1-1b18` 与同名分支已退役删除。实例隔离只靠 `MOWER_DATA_DIR`。

**部署产物集中在 `/Users/mac/mower`**（与代码仓分离，避免和其它项目混在 `software_project` 里被误删）：

```
/Users/mac/mower/
├─ data/
│  ├─ playcover-acc1/   # 账号1 = PlayCover 副号
│  ├─ playcover-acc2/   # 账号2 = PlayCover 主号
│  └─ avd/              # 备用 = AVD（特殊时使用）
├─ maa-playcover-acc1/  maa-playcover-acc2/  maa-avd/   # 每 profile 一份独立 MAA 工作副本
└─ bin/
   ├─ start-playcover-acc1.sh  start-playcover-acc2.sh  start-avd.sh
   └─ stop-all.sh
```

| | playcover-acc1（账号1） | playcover-acc2（账号2） | avd（备用） |
|---|---|---|---|
| 后端 | PlayCover 127.0.0.1:**1718** | PlayCover 127.0.0.1:**1717** | AVD emulator-5554 |
| 包名 `playcover_bundle_id` | `com.hypergryph.arknights.dual` | 空→官方 `com.hypergryph.arknights` | — |
| `MOWER_DATA_DIR` | `~/mower/data/playcover-acc1` | `~/mower/data/playcover-acc2` | `~/mower/data/avd` |
| MAA | `~/mower/maa-playcover-acc1`（`CompatMac`） | `~/mower/maa-playcover-acc2`（`CompatMac`） | `~/mower/maa-avd`（`General`） |
| webview 端口 / token | **58010** + 固定 token | **58011** + 固定 token | **58012** + 固定 token |
| Python | `venv/bin/python`（3.12，GUI） | 同左 | 同左 |

> 注意：`playcover-acc1` 与 `avd` 是**同一个游戏号**，二者**绝不同时运行**（会挤号）。AVD 仅作特殊备用。

## 二、启动 / 停止

```bash
# 启动（必须落在用户自己的 Terminal 进程下；从自动化会话后台拉起会被会话进程树回收杀掉）
~/mower/bin/start-playcover-acc1.sh
~/mower/bin/start-playcover-acc2.sh
~/mower/bin/start-avd.sh          # 需先启动 Android 模拟器 emulator-5554

# 停止（三套一起优雅停）
~/mower/bin/stop-all.sh
```

launcher 实质：`MOWER_DATA_DIR=<profile>` + 代码仓 venv 跑 `./webview_ui.py`。

`stop-all.sh` 的停止顺序：先打 HTTP `GET /stop`（带 `webview.token`，触发 `@save_state` 落库 + 停 worker，等同 UI「停止任务并保存」）→ 再发 `SIGINT`（mower 的优雅关闭链：停 worker→收尾游戏→存盘→关设备/日志）→ 30s 未退降级 `SIGTERM` → 再不退 `SIGKILL`。只命中 `MOWER_DATA_DIR` 在 `~/mower/data` 下的主进程（跳过 `--desktop-worker` 子进程）。

- **为何不是直接 `kill -TERM`**：mower 没注册 SIGTERM 处理器，Python 默认不跑 `atexit`，`kill -TERM` 会丢未落盘状态。
- **固定端口/token 的前提**：`desktop_port` 仅当 `webview.token` 与 `webview.port` 都设置时才用固定端口（否则随机口）；且设了 token 后 mower 绑 `0.0.0.0`（局域网可达、靠 token 鉴权）。实例若是改 token 之前启动的，`/stop` 打不通会自动退回 SIGINT（仍优雅存盘），下次用 launcher 重启即走 `/stop`。
- **别在设备设置页整表重存配置**：`playcover_bundle_id` 是新增字段、UI 未暴露，覆盖式保存可能把它冲回空。

## 三、PlayCover 后端的关键事实（勿重测）

- PlayTools 协议：2 字节大端长度 + ASCII 命令（`protocol.py`）。4 字节小端探测必超时。
- 双开靠**改 Bundle ID 的第二份 app**（`com.hypergryph.arknights.dual`）实现：每实例在 PlayCover `App Settings/<包名>.plist` 有独立 `maaToolsPort`（副号 1718 / 主号 1717），且 `bypass/maaTools/playChain/resolution` 等均按包名各存一份。客户端虽内置反作弊（`tersafe2.framework`/`RiskControl.bundle`），但改包名后副号可正常登录进主界面（2026-12-12 实测，命门证伪）。
- `client.terminate()`（TERM）不真关游戏，只会服务僵尸化（进程活、端口占、无应答）。真关用 `osascript -e 'tell application id "<包名>" to quit'`；mower 按 `playcover_bundle_id` 选择拉起/结束/`pgrep` 的包名（见修复 `5b2bb0d76`）。
- **窗口必须保持最大化**：PlayTools 画布跟随窗口大小，缩窗后画布变小→mower 放大重采样→识别退化（表现为房间名单/信用商店等玄学失败）。`device.py` 连接时内容条带低于基准会打 WARNING（含「低于基准」），排查先 grep 这条。
- 锁屏不影响 SCRN；但 SCRN 可单独僵尸（握手 OK、SCRN 永久超时+socket 泄漏），靠 `launch()` 自愈（判僵尸→quit→wait≤30s→open→poll）。
- MAA 连接 PlayCover：`maa_needs_adb=False` + `maa_touch_option="MacPlayTools"` + `maa_conn_preset=CompatMac` + 跳过 guard_adb。

## 四、修复历史要点

- 本会话新增：`5b2bb0d76` 按实例 Bundle ID 拉起/结束（修双开误控另一账号）；`7d311bd69` 窗口标题/托盘显示所驱动实例（端口+账号）。
- 宿舍「名单滚动/计时重读后未确认」类失败（PlayCover 特有、AVD 不复现）：根因是 PlayCover 滑动抬手残留速度导致惯性漂移 + 固定坐标零余量探针，已由 `86b6fe431`/`b3ab21679`（惯性漂移）与 `9a326b462`（端点判据留余量）修复。
- 更早的 PlayCover 落地/防休眠/卫戍契约/公招卡死等历史见 git log（`git log --oneline | grep -iE 'playcover|recruit|schedule'`）。

## 五、常用命令速查

```bash
# 区分实例归属（命令行都是相对 ./webview_ui.py，pgrep 按路径区分不了；看 MOWER_DATA_DIR）
for p in $(pgrep -f webview_ui.py); do echo "$p: $(ps eww -p $p 2>/dev/null | tr ' ' '\n' | grep '^MOWER_DATA_DIR=' || echo '<未设置>')"; done

# 健康：未核实/ERROR 计数（改 profile 名）
tail -f ~/mower/data/playcover-acc1/log/runtime.log

# PlayCover 只读验证（不抢正在被 mower 占用的单一连接；先停该 profile 的 mower）
cd /Users/mac/software_project/arknights-mower
MOWER_DATA_DIR=~/mower/data/playcover-acc1 venv/bin/python -m arknights_mower.utils.device.playcover.verify --address 127.0.0.1:1718

# 推送（origin = clousky2020/arknights-mower-mac，必须 SSH）
git push origin mac-avd

# 测试（只跑相关文件；全量 pytest 曾吃 48GB 内存，禁跑）
/Users/mac/software_project/arknights-mower/.venv/bin/python -m pytest arknights_mower/tests/<相关>_tests.py -q
```
