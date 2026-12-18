# JetMax 板载抓取现场联调单

适用 AstrbotEX 的 JetMax 固定腕真机分支及 [jetmax_control 98aeb87](https://github.com/sssxy-Mr2p5pi/jetmax_control/commit/98aeb879d083a588ac5e45299571be8af270a6f5)。这份计划供现场同事执行。当前版本仅通过离线验收，真机各项均待测。不要把下列合成案例、旧版空载数据或模拟动作当成现场结论。

## 1. 核对版本和回退条件

- [ ] 记录 Nano 型号、JetPack、ROS 2、Python、PyTorch、相机序列号、当前驱动进程与启动参数。备份原服务单元、覆盖项、环境、驱动配置及 EX 数据目录。保存切换前的安装路径和文件哈希。整个流程只保留一个关节总线驱动和一个 Gemini 采集发布者。
- [ ] 在新目录解包 `nano.tar.gz`，进入该目录执行 `sha256sum --quiet -c SHA256SUMS`。核对 `deploy/fixed_wrist/driver.yaml` 与运行驱动配置的 SHA-256。候选为 0.3.0。先构建和检查消息接口，现场确认回退路径后才切换服务。安装方法见同目录 README。
- [ ] 交付默认 `observe`，`capture_timing_verified=false`。首次启动保持各轴锁定。确认操作者能独立停止设备，桌面无障碍、连杆和转台路径无干涉。暂用稳定、轻、可从上方夹取的物品，避开之前重量未知的黑块。夹爪只能确认 PWM 指令写入。
- [ ] 控制进程需要包内 requirements.txt。视觉进程另需要 requirements-vision.txt、与 Jetson 匹配的 torch 和 torchvision、OpenCV、pyorbbecsdk、Humble 的 Python 接口及自定义消息。先在独立环境确认可导入。不要用通用桌面 PyTorch 包替换现场的 Jetson 版本。

| 轴 | 原始指令范围 | 停稳要求 |
| --- | --- | --- |
| 底座转台 | 35–970 raw | ±5 raw，连续 400 ms |
| 大臂 | 224–668 raw | ±7 raw，连续 400 ms |
| 小臂 | 472–668 raw | ±7 raw，连续 400 ms |
| 夹爪 | 10–83° | 预开及释放为 10°，无角度和力回读 |

扩大的是三轴指令范围。TCP 工作区、桌面、单轴中间姿态、可用开度和新鲜反馈仍限制路线。没有新增移动底盘控制或动态障碍物规划。

## 2. 先做只读验证

在 Nano 候选根目录运行。先加载现场正在使用的关节接口覆盖环境。下列命令要求当前 Python 为 EX 环境，GEMINI_PYTHON 指向视觉环境。未确认实际版本和回退路径前，不改服务。

```bash
source /opt/ros/humble/setup.bash
source "${JETMAX_INTERFACE_SETUP:?set active interface setup.bash}"
export ROS_DOMAIN_ID=0 ROS_LOCALHOST_ONLY=1 RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export ASTRBOTEX_DATA_DIR="$PWD/data" PYTHONPATH="$PWD:$PWD/gemini:${PYTHONPATH:-}"
mkdir -p evidence
python -m scripts.fixed_wrist.probe_ex --seconds 10 "evidence/readonly-$(date +%s).jsonl"
```

- [ ] 确认四轴会话一致，三轴 raw 与反馈序号持续更新，接口字段有效。记录驱动容差、控制开关和时间戳。没有首条 PWM 写入时允许夹爪指令缓存为空。三轴反馈不可用时，先排查驱动与电源。
- [ ] 核对 Gemini 305 的实际序列号与现场安装。原配置为 CV2TC510009H。RGB、对齐深度和 CameraInfo 共用同一次曝光和帧头。发布程序从实际视频流读取内参，EX 使用已有转台外参、桌面平面和肩肘映射。若已有对应发布器，勿重复启动。缺少发布器时才在已加载上述环境的独立终端运行下列命令。

```bash
"${GEMINI_PYTHON:?set vision interpreter}" scripts/fixed_wrist/publish_gemini.py --serial CV2TC510009H
```

另一个终端启动板载采集。启动器默认读取 astrex-jetmax-joints-readonly.service 的在用配置和接口路径。若现场服务名、工作目录或配置路径不同，先核实启动器与当前部署是否匹配。

```bash
export JETMAX_DEVICE=cpu
./start-capture --onboard 30
```

- [ ] 查看 `evidence/station.*/accepted.jsonl` 和 `data/fixed_wrist/camera1.json`。记录 Gemini 有效帧数、曝光到结果的中位数和 P95 延迟、内存、温度、GPU 负载及关节反馈龄。必要时验证与现场依赖匹配的 `JETMAX_DEVICE=cuda:0`。控制路径拒绝年龄超过 1000 ms 的图像，关节反馈独立按 200 ms 检查。先查采集、配准及三套权重的耗时，不能用模型响应超时替代本地数据时效。
- [ ] 用原生方向核对配准、时间戳、曝光前后停稳反馈、工具安装、桌面和可达区域。初始未核验时 `validated_exposure=false` 符合预期。仅在现场证据支持后，将数据目录 `profiles/default/jetmax_real.json` 内的 `fixed_wrist.capture_timing_verified` 改成 true，仍保留 observe。重启采集，确认新曝光已验证、驱动配置一致、图像和深度配对。没有验证通过的帧就停在此处。
- [ ] 机器配置页默认自动适配。先拔除腕摄验证 Gemini 单路结果，再接入腕摄。腕摄无标定时仅显示在线状态。有内参、外参、时间差上限且已同步时才能提供辅助画面。严格双摄模式要求两路有效。保存配置前停止 EX 运行时，保存后重启采集。

## 3. 验证语义和位置

- [ ] 启动 `./start-capture --onboard` 持续采集。EX 使用相同的数据目录和 ROS 环境。可在本机启动 `python -m astrbot_ex.core.api_server --host 127.0.0.1 --port 8765 --tick-hz 20`。通过已授权的网页或 A.E.B. v2 通道操作。选择支持 Chat Completions 和图片输入的模型。首次使用外部服务前确认现场允许传送候选描述及必要的相机图片。
- [ ] 先只核对每帧候选。建议取至少 10 帧，分别摆放蓝色异形杯、深紫色容器、其他干扰物。记录编号、候选框、备选标签、HSV、可见投影宽度、中心点及深度是否有效。复核目标不见、目标重复和无有效深度时没有动作。图像尺寸只能估计可见表面，透明、反光或开口容器需单独验证。
- [ ] 保持轴锁，检查模型连接和图片能力。离线接口测试只验证请求、响应和绑定。现场首次允许动作前，单独查看候选并核对预期编号。不要把执行接口当预览接口。模型接收当帧 JSON，必要时追加同帧图像。没有可用候选时不会让模型编造坐标。

## 4. 空载和实物分开验收

- [ ] 在具备独立停机条件的空场，先用现有受控空载流程核实预开、到位、取消和停止回执。旧版三个空载点为转台坐标 (200, 0, 110)、(200, 0, 58)、(200, 0, 88) mm。它们仅适用于已复核的原工装，空载专用脚本与抓取采集不可并行。保留这次实际回读，历史航点不能替代现场检查。
- [ ] 确认上述各项后停止运行时，在当前数据目录切换 `fixed_wrist.mode` 为 `commissioned`，重启采集和 EX。启用 worldstate、jetmax_joint、jetmax_basic_actions。核对各轴权限和动作目录后按需放行。先检查可见、稳定、开度足够的单件轻物。禁止在夹口放手或量具。
- [ ] 通过同一调用方和会话，读取 `jetmax.catalog.get`，用其版本提交一个 `jetmax.execution.submit` 步骤，例如“把蓝色杯子抓起来”。结构化模式可用“抓取 #1”。直接抓取已包括预开和接近。每次只提交一次，保存 request_id、execution_ref，按引用查询 `jetmax.execution.get`，通信慢时不要用新请求号重复提交。
- [ ] 每段检查 Goal、驱动会话、写入时刻和原始回读。默认悬停高度比目标中心高 65 mm，先下探、按宽度闭合，再检查一次夹爪下方是否只有一个有效目标。可见缝隙、目标缺失或多解时终止。两指边缘贴合时补 1°，可配置 2°，封顶 83°。边缘不可判时不追加紧。默认微抬 15 mm、抬至相对抓取点 30 mm、保持 2 s。
- [ ] 分开记录“动作已完成”和“物体实际随动、保持、放回”。`grasp_assumed=true`、`grasp_verified=false` 只表示按假设执行。C 组可能显示 `waiting_assessment`，同时查看物理终态。确认需要放回时在同一会话提交“放回原处”。结构化模式用“放回 jetmax_real_table_front_v1”。当前位置和抓取记录匹配后才能回原支撑点并发送释放指令。

## 5. 停止、回退和记录

遇到 IO 超时、反馈过期、运动异常、模型选错、会话变化或停止回执不明，立即停止当前序列并保存现场。可能持物时先保护物体和人员，不自动松爪。不要重启后自动重放。确认停止后锁回各轴，停止采集和运行时，恢复 observe，必要时恢复旧目录和旧服务。核对仅有一份驱动及其配置生效。

| 现场填写 | 结果及证据路径 |
| --- | --- |
| 两仓库提交、驱动与模型哈希、备份路径 | 待测 |
| 四轴只读记录、Gemini 配准和曝光、P95 延迟 | 待测 |
| 单摄、自动辅助、候选与模型选择 | 待测 |
| 空载动作、取消、停止回执 | 待测 |
| 实物抬升、保持、放回、最终权限状态 | 待测 |
