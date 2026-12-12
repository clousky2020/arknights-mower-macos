# 双实例运行档案（账号 1 = AVD，账号 2 = PlayCover）

> 更新：2026-12-12。本文档供后续会话快速接上下文，记录两个 Mower 实例的区分方式、
> 启动命令、当前代码状态与本轮修复历史。

## 一、两个实例怎么区分（后续对话必读）

| | 账号 1 | 账号 2 |
|---|---|---|
| 工作目录（cwd） | `/Users/mac/software_project/arknights-mower` | `/Users/mac/software_project/arknights-mower/.agents/worktrees/dsh-ef5479f1-1b18` |
| 数据目录 `MOWER_DATA_DIR` | 未设置（默认主检出 `config/`） | `/Users/mac/software_project/mower-account2` |
| 设备后端 | AVD（Android 模拟器，adb） | PlayCover（iOS，PlayTools，127.0.0.1:1717） |
| 日志目录 | `/Users/mac/software_project/arknights-mower/log/` | `/Users/mac/software_project/mower-account2/log/` |
| Python | `venv/bin/python`（3.12，GUI 用） | 同左（GUI 用）；测试用 `.venv`（3.14） |
| 配置文件 | `<主检出>/config/conf.yml` | `/Users/mac/software_project/mower-account2/config/conf.yml` |
| `rogue.mode` | 0（刷等级） | 1（刷源石锭，锭已满 999） |

**区分命令**（cwd 是唯一可靠判据，命令行都是相对路径 `./webview_ui.py`，`pgrep -f` 按路径匹配不到主进程）：

```bash
for p in $(pgrep -f webview_ui.py); do echo "$p: $(lsof -a -p $p -d cwd -Fn 2>/dev/null | tail -1 | sed 's/^n//')"; done
```

**启动账号 2**（已验证，勿改动 start.sh 的 cd 与 MOWER_DATA_DIR）：

```bash
cd /Users/mac/software_project/mower-account2 && nohup ./start.sh > /tmp/acc2_start.log 2>&1 &
```

**停止账号 2**：只杀 cwd 为 worktree 的进程；账号 1 的主进程 PPID 链是 `56993 → 56985`（shell），账号 2 是 `主进程 → 1`。杀之前务必用上面的命令核对 cwd，历史上曾因 pgrep 误匹配导致两个实例同时运行、互抢游戏（表现为修复"不生效"、日志交错）。

**关键教训**：主进程命令行是相对路径，`pgrep -f <worktree路径>` 只能匹配到 worker，不能匹配到主进程。判断实例归属一律看 cwd。

## 二、本轮（2026-12-10 ~ 12-11）修复历史

提交分支 `dsh-ef5479f1-1b18`，已全部推送 origin（clousky2020/arknights-mower-mac）并合入 `mac-avd`。

1. **`067c09bf9` feat(device)**: PlayCover 后端全量落地（`arknights_mower/utils/device/playcover/` 七个模块 + 预检 + UI 预设 macos.playcover + MAA 传输适配 + 无按键后端 `supports_keyevent`/`tap_return_button` + return/return_light/return_close 模板）。
2. **`676d828ee` fix(schedule)**: `room_detail_ready` 判面板白色背景带（`img[4:26, 1300:1650]` 全像素 ≥252），干员卡片边界判亮度骤降（dy∈0..3，降幅 ≥100），兼容后端抗锯齿差异。
3. **`2afc672c3` fix(timer)**: 倒计时 OCR 确认判据改字形轮廓对称差（XOR 最小 + 次优字差异 ≥8 + 字形区外暗边 ≤48）。
4. **`2f0fe47f6` fix(timer)**: `resident_timer_is_blank` 裁掉条带尾部连续整行暗于 131 的像素（PlayCover 卡片下沿比固定 35 行条带短 4 行）。
5. **`d3c0a1133` fix(schedule)**: `read_operator_time` 宿舍读时失败时先判 `_slot_timer_is_blank(cord)`——空栏按满心情处理返回 `datetime.now()`，非空栏才抛 `RecognizeError`。修复了宿舍 1 第 4 岗满心情卡死（心情读数 23.9 走不到原 `measured == 24` 分支）。
6. **`1f585c1f7` + `3599510ea` fix(playcover)**: `launch()` 不再见了进程就杀——先 `_connect_within(launch_timeout)` 连接+截图验证；`_connect_within` 用 `capture_frame()` 做健康检查（握手 OKAY 不代表截图线程活着，僵尸态连接成功但 SCRN 永久超时）。
7. **`6ec8ec341` fix(playcover)**: `DeviceUnavailable` 改继承 `ConnectionError`（原 `RuntimeError`）。worker 循环的 RuntimeError 分支连续两次即 raise，且 `wait_for_recovery` 只重试 `RECOVERABLE_DEVICE_ERRORS`（ConnectionError 系），僵尸超时第二次会终止 worker（12:12 实测停摆 7 分钟并导致订单过期漏单）。改后走 ConnectionError 分支 + 30 秒冷却重试。**漏单根因闭合**：漏单不是 PlayCover 卡顿，是 worker 停摆窗口内订单过期——修好本条即消除该类漏单。

## 三、PlayCover 后端的关键事实（勿重测）

- PlayTools 协议：2 字节大端长度 + ASCII 命令（`protocol.py:65 encode_request`）。4 字节小端探测必超时。
- `client.terminate()`（TERM）不能真正关游戏，只会让服务僵尸化（进程活、端口占、无应答）。真关用 `osascript -e 'tell application id "com.hypergryph.arknights" to quit'`（bundle id 而非名字，锁屏下也有效）。
- MaaTools 的截图线程可单独卡死：握手 OKAY、VERN 正常，但 SCRN 永久超时，且伴随 socket 泄漏（数千 CLOSED/CLOSE_WAIT）。唯一恢复手段 = 退出游戏进程重启。
- 锁屏不影响 SCRN（多次锁屏下正常截图）；但 SCRN 卡死的具体诱因未查明，属游戏/MaaTools 侧问题，Mower 靠 launch 自愈（判僵尸→quit→wait exit≤30s→open→poll）。
- MAA 连接：`maa_needs_adb=False` + `maa_touch_option="MacPlayTools"` + 空 adb + 跳过 guard_adb。已 6+ 次连接成功，0 报错。
- 空闲 >300s 的动作映射（`_get_idle_action`）：`close_simulator_when_idle=true` 时因 `owns_simulator=False` 走 `exit`（关游戏）。
- **PlayCover 游戏窗口必须保持最大化，勿拖动、勿改尺寸、勿双击标题栏还原**：PlayTools 报的游戏画布跟随窗口大小，窗口缩小后画布随之变小（实测缩窗时仅 1226×690 内容条带），mower 放大重采样到 1920×1080 标准帧后识别整体退化——表现为房间名单滚动失败（14~57 次/小时）、信用商店进不去等"识别类玄学错误"；窗口最大化后画布恢复 1920×1080，该类错误归零（2026-12-12 实测）。PlayCover 设置里的 `resolution=2 / windowWidth=1920 / windowHeight=1080` 需要配合足够大的窗口才能兑现。`device.py` 连接时会自动检测：内容条带低于基准即打 WARNING（含"低于基准"字样），排查识别错误先 grep 这条日志。

## 四、账号 2 当前运行状态（留档时点）

- 单实例运行（12:19 启动），MAA 理智作战进行中，宿舍读时正常，未核实 0 次。
- `caffeinate -d -i -t 43200` 已重启（PID 会变，消失时 SCRN 可能受影响，建议每次会话检查 `pgrep caffeinate`）。
- MAA 肉鸽偶发「任务出错：自动肉鸽」（卡在招募组合页），MAA 侧问题，会自动恢复，无需处理。
- 遗留：信赖收取不及时——账号 2 跑单间隔短，队列几乎一直有任务，收集流程轮不到。用户已接受现状，不改。
- 遗留：`room_scroll_recovery_tests.py` 4 个失败在纯上游 alpha 也失败，与本分支无关（已验证基线）。

## 五、常用命令速查

```bash
# 账号 2 日志（最新）
tail -f /Users/mac/software_project/mower-account2/log/runtime.log

# 健康：未核实/ERROR 计数（本 run）
python3 - <<'EOF'
lines=open('/Users/mac/software_project/mower-account2/log/runtime.log').readlines()
idx=[i for i,l in enumerate(lines) if '开始运行Mower' in l]
seg=lines[idx[-1]:] if idx else lines
print('未核实:', sum(1 for l in seg if '恢复倒计时未核实' in l and 'DEBUG' not in l))
print('ERROR:', sum(1 for l in seg if 'ERROR' in l and 'DEBUG' not in l))
EOF

# PlayTools 健康探针（握手→VERN→SCRN）
# 见 arknights_mower/utils/device/playcover/protocol.py；SCRN 超时=僵尸态

# 推送（必须 SSH）
git push git@github.com:clousky2020/arknights-mower-mac.git dsh-ef5479f1-1b18
git push git@github.com:clousky2020/arknights-mower-mac.git mac-avd

# 测试（只跑相关文件；全量 pytest 曾吃 48GB 内存，禁跑）
/Users/mac/software_project/arknights-mower/.venv/bin/python -m pytest arknights_mower/tests/<相关>_tests.py -q
```
