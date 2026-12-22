# AstrEX

把 LLM/VLM 的决策能力接入标准 ROS 2 系统的具身执行框架。

AstrEX 位于推理模型与机器人底层控制之间：大脑负责理解与规划，小脑负责在候选动作中做选择，框架负责校验、授权、派发与停止证明。机器人侧不需要安装任何 AstrEX 组件，照旧是标准 ROS 2 节点与消息。

[架构](#架构) · [特性](#特性) · [安装](#安装) · [快速开始](#快速开始) · [插件开发](#插件开发) · [通信](#通信) · [兼容性](#兼容性) · [文档](#文档)

## 架构

```text
                    用户指令 / 摄像头画面 / 任务请求
                              |
                              v
        +-------------------------------------------+
        |  大脑：LLM / VLM（经 AstrBot 接入）         |
        |  意图理解、多模态感知、任务规划                |
        +-------------------------------------------+
                              |
                    当前 Goal + 已绑定参数
                              v
        +-------------------------------------------+
        |  小脑：决策后端 + 视觉模型                   |
        |  Laya / mock / Jev，YOLO                  |
        |  在给定候选中选择，不生成参数或下一步           |
        +-------------------------------------------+
                              |
                        选中动作 + 置信度
                              v
        +-------------------------------------------+
        |  AstrEX：校验、授权、派发、记账               |
        |  ROS 2 端口、QoS、队列、安全限幅              |
        +-------------------------------------------+
                              |
                    标准 ROS 2 topic / 原生消息
                              v
        +-------------------------------------------+
        |  机器人：底盘、机械臂、相机、雷达、下位机        |
        +-------------------------------------------+
```

| 层    | 职责                 | 当前实现                                   |
| ---- | ------------------ | -------------------------------------- |
| 大脑   | 语义理解、多模态感知、任务规划    | 经 AstrBot 接入的 LLM/VLM                  |
| 小脑   | 候选动作选择、端侧视觉推理      | Laya（约 421M 参数编码器）、mock、Jev；YOLO 视觉插件  |
| 执行框架 | 动作校验、授权、派发、记账、停止证明 | AstrEX runtime、Dispatcher、Actor、Ledger |
| 设备层  | 实时控制、硬件保护          | 插件 + 机器人原有控制器或 ROS 2 节点                |

一次完整回合：

1. 插件把视觉、雷达、遥测写入进程内 TopicBus，附时间戳与 `ttl_ms`。
2. 框架合成世界状态，生成上下文（可用动作、参数 schema、观测新鲜度）与 `context_id`。
3. 大脑给出当前步骤，小脑在候选中选择，返回 choice 与 score。
4. 框架校验上下文有效期、动作所有权、JSON Schema、观测 TTL、运行状态，任一不通过则整轮拒绝。
5. 通过的动作进入 Dispatcher，由插件 actor 执行，过程写入 Ledger。
6. 失败或环境变化时，先关闭 gate、取得停止证明，再允许重规划；已完成的前缀不重放。

### 当前决策链路与任务边界

- `HostTask` 是 Host/A.E.B 持有的多步骤任务；`currentGoal` 是交给 EX 的一个当前步骤及已绑定参数，不是整份计划。EX 不自行生成下一步 Goal。
- 普通聊天由同一 LLM 选择直接回复、澄清或调用请求局部的 `manage_astrbotex_task`，不另设 router 模型或逐任务 admin-only/审批。Host 提供可信身份、任务归属与持久化受理回执；已有任务的本人 update/cancel/review 不因 EX disabled 或规划 provider 不可用而失去控制入口。
- provider 支持固定 `jev-1.13.0` 和 `typed-decisions`、schema v2 连接配置、Laya external/owned 分离及无动作的最小推理 probe。保存或 probe 不启动 runtime、不授执行；EX 启用操作应用所选配置、切换 decision control mode、启动 runtime 并启用生产执行 gate，仍需新的当前 Goal。
- EX 在 dispatch 前拦截低置信选择或 `request_replan`，保留原 choice/score；先关 gate、取得实际停止证明、持久化退役草稿，再经当前 Goal/epoch 的 CAS 退役并发布反馈。证明/存储失败不冒充成功；Host 只重规划未完成后缀，已完成前缀不得重放。正常模型 wait 不隐式变成重规划。
- 目录使用已加载的 manifest/config 与实际插件 generation/state，并核对当前磁盘差异和有界 guide；未就绪、目录变化或 guide 不可用的 owner 可见但不可执行。不把磁盘新版本冒充已加载版本。

普通 Host 回复的去重边界是受支持的 buffered 消息路径中的一个逻辑结果，不是保证送达或每个物理消息包恰好一次；第三方强制 live/streaming、主动发送和直接 `event.send` 不在该保证内。详见 [技术说明](TECHNICAL.md#host-工具与公开回复边界)。


## 特性

在 Dashboard 的「感知订阅」页，可以给 EX 模型、上层 AstrBot 和插件选择数据来源及字段。[订阅与读取接口](docs/worldstate.md)

- **双脑分工**：大脑只做规划，小脑只做选择，两者都不直接下发硬件指令。候选动作、参数与下一步由框架和 Host 绑定。
- **标准 ROS 2 接入**：插件通过 rclpy 创建标准节点，收发标准消息类型，QoS 使用 ROS 自带的 `qos_check_compatible` 校验。`ros2 topic echo`、rviz 等常规工具可直接观察，对端无需安装 AstrEX。
- **动作契约校验**：上下文有效期、动作所有权、参数 JSON Schema、观测 TTL、运行状态五项检查，不通过则整轮拒绝，不做部分执行。
- **可证明的停止**：停止回执必须匹配 `operation_id + state=proven`。HTTP 200、本地 cancel 成功、健康检查通过都不构成证明，拿不到就标记 uncertain 并拒绝重启。
- **插件热插拔**：六类插件目录，声明式 `plugin.json`，安装、启用、停用、改配置、卸载均可在 Dashboard 或 HTTP API 完成，无需重启服务。
- **多平台**：Windows、Linux、Docker；amd64 与 arm64；ROS 2 Humble 与 Jazzy。换机体只需替换 control 与 perception 插件。
- **实例快照**：`profiles` 与 `plugins` 打包为 `astrbotex-instance-snapshot` v1，支持跨机器迁移配置与插件状态。

## 安装

### 环境要求

| 项         | 要求                                                      |
| --------- | ------------------------------------------------------- |
| Python    | 3.10 及以上                                                |
| 操作系统      | Windows 10/11、Ubuntu 22.04 / 24.04                      |
| ROS 2（可选） | Humble（Python 3.10）或 Jazzy（Python 3.12），解释器需与 ROS 二进制匹配 |
| 容器（可选）    | Docker + Compose                                        |
| 对话与语音（可选） | AstrBot 与 A.E.B 桥接插件                                    |

### 从源码安装

```bash
cd /path/to/AstrEX
python -m pip install -e .
```

Python 包名与环境变量前缀分别是 `astrbot_ex` 和 `ASTRBOTEX_`，与项目名 AstrEX 不同。

### Docker

```bash
docker compose up --build                                                      # 普通模式
docker compose -f compose.yml -f compose.ros2.yml up -d --no-deps astrbotex    # ROS 2 模式
```

## 快速开始

### 1. 启动服务

```bash
python -m astrbot_ex.core.api_server --host 127.0.0.1 --port 8765 --tick-hz 20
```

Windows 也可使用 `.\scripts\run_api_server.ps1`。

### 2. 打开 Dashboard

```text
http://127.0.0.1:8765/
```

Dashboard 与 HTTP 服务共用端口，默认只监听本机。首次打开时创建唯一的管理员账号，输入两次相同的密码后直接进入控制台。密码至少 8 位，须含大写字母、小写字母和数字。后续使用用户名和密码登录。登录状态最长保留 30 天，刷新页面或重启服务后仍有效。点击顶部的“退出登录”可立即注销本次会话。

从旧版升级时也需要首次注册。旧版 `secrets/admin.token` 已停用，原文件不会被自动删除。账号和会话保存在数据目录下的 `secrets/dashboard.sqlite3`，请持久化该目录。配置快照不包含账号数据。

显式开放远程管理地址后，该地址也可以完成首次注册。首个完成注册的人将成为唯一管理员。建议先在可信环境完成注册，远程访问请使用 SSH 隧道或受保护的专用网络，避免通过不可信的明文 HTTP 发送密码。脚本接入方式见[管理登录说明](docs/B08-DECISION-MANAGEMENT.md#1-访问与秘密边界)。

### 3. 启用插件

在插件页确认目标插件已被发现并启用。启用状态不代表可运行：插件目录、manifest、Python 依赖、设备权限与外部服务需同时满足。

### 4. 接入 ROS 2（可选）

在 Dashboard 的“06 环境”切换到 ROS 2 模式。普通模式只预加载搜索路径，不创建 ROS Context、不建节点、不占用 DDS 资源。

Linux 原生部署：

```bash
python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r requirements.txt
source /opt/ros/humble/setup.bash
cd ros_interfaces && colcon build --merge-install && cd ..
bash scripts/run_ros2.sh
```

切换后先查看环境页的预检报告，确认 `rclpy`、RMW、overlay 与接口包状态，再进入下一步。

### 5. 启动 runtime

环境就绪不等于任务开跑。ROS 2 模式保存后会在下次启动时恢复，但 runtime 不会自动启动，需手动开始。首次验证建议在仿真或无动力环境完成。

## 插件开发

插件是适配不同机体的唯一入口。目录按职责分类，不按硬件分类：

| 目录             | 职责                         | 典型能力                                         |
| -------------- | -------------------------- | -------------------------------------------- |
| `vision/`      | 相机、视觉模型桥接、检测结果标准化          | `vision_provider`                            |
| `perception/`  | 雷达、定位、位姿、里程计、前向距离          | `telemetry_provider`                         |
| `control/`     | 运动意图下发、协议编解码、CAN / 串口 / 总线 | `motion_bridge`、`transport`、`protocol_codec` |
| `decision/`    | 规则、策略、技能、状态机               | `rule_plugin`、`policy_plugin`、`skill_plugin` |
| `interaction/` | 麦克风、扬声器、语音链路               | `mic_input`、`speaker_output`                 |
| `special/`     | 调试、追踪、诊断                   | `trace_plugin`                               |

一个插件由目录加 `plugin.json` 构成。框架只承认清单中声明的能力与动作，仅实现 Python 方法不会自动注册为可用动作。

```json
{
  "id": "ros2_echo",
  "name": "ROS 2 通信示例",
  "version": "0.1.0",
  "entry": "main.py",
  "provides": ["trace_plugin"],
  "enabled_default": false,
  "ros2": {
    "schema_version": 1,
    "ports": [
      {"id": "text_in", "direction": "subscribe",
       "message_types": ["std_msgs/msg/String"],
       "default_topic": "/ex_demo/input",
       "qos_preset": "reliable_volatile",
       "queue": {"capacity": 8, "overflow": "reject_new"}},
      {"id": "text_out", "direction": "publish",
       "message_types": ["std_msgs/msg/String"],
       "default_topic": "/ex_demo/output",
       "qos_preset": "reliable_volatile"}
    ]
  }
}
```

对应实现（`examples/ros2_echo/main.py`）：

```python
class Plugin:
    def __init__(self, context):
        self.context = context

    def on_load(self):
        self.input = self.context.ros.subscribe("text_in")
        self.output = self.context.ros.publisher("text_out")

    def on_worker_step(self):
        packet = self.input.get_nowait()
        if packet is None:
            time.sleep(0.01)
            return
        text = packet.message.data
        self.context.topic_bus.publish_payload(
            "ros2_echo.received", timestamp=time.time(),
            source="ros2_echo", payload={"text": text})
        if self.output.status()["resource_created"]:
            message = self.output.new_message()
            message.data = text
            self.output.publish(message)
```

约束：

- 每个插件由独立 actor 线程串行执行，默认单次调用超时 2 秒，慢设备不影响 runtime tick。
- 高频 `on_tick` 会合并，避免邮箱堆积。
- 插件发布事实，动作由 runtime 裁决，不允许多个插件同时下发运动指令。
- 插件是受信代码，不是安全沙箱。
- 有控制输出的插件需实现 `on_environment_deactivating` 并调用 `publish_stop()`；钩子失败标记 `quiesce_failed`，普通发送保持关闭。

可参考的实现有两个：`examples/ros2_echo`（ROS 2 端口收发，默认禁用）与 `plugins/vision/astrbotex_embedded_yolo_vision_plugin`（YOLO 视觉，默认禁用）。旧硬件插件已归档。

### 动作插件与接入

移动抓取模拟插件仅用于自动化测试，不属于运行时自动发现的内置插件。协议说明见 [移动抓取测试夹具](tests/fixtures/mobile_manipulation/guide.md)。

外部机器人插件通过 `create_primitive_provider(observations, registry)` 提供动作目录及参数绑定。在插件管理中安装 ZIP、配置 ROS 端口并启用。JetMax 的四个元动作和 ROS 包由 [JetMax-Control](https://github.com/sssxy-Mr2p5pi/jetmax_control) 维护。

JetMax 抓取使用 [Control 的实机配置与采集脚本](https://github.com/sssxy-Mr2p5pi/jetmax_control/tree/codex/jetmax-control-split-20261222/deploy/fixed_wrist)。关节插件直接接收各轴反馈。WorldState 可选择读取设备输出，关闭观测视图不会停止关节反馈。机器配置页通过基础动作插件读取和更新配置。保存配置不会解锁关节。

已有上层结构化动作时，选择 `structured` 后端，通过 A.E.B 在指令段中传入 `structured_action`。使用模型从文本填参时，选择 `openai_json` 并配置兼容的服务地址、模型和凭据。两条路径均由已启用的元动作插件校验参数，再交给 EX 执行。

### 上层结构化动作

在 Dashboard 的「决策」页选择「上层结构化动作」并保存。启用 EX 前可测试本地入口；它需要恰好一个已启用且就绪的动作插件，测试本身不会调用模型或执行动作。

可信上层通过控制通道调用 `upper.steps.inject`，为每个指令段提供插件能识别的 `structured_action` 对象。原有的 `text` 字段仍然必填。动作由插件声明，可通过 `upper.capabilities.get` 查询；批次进度通过 `upper.primitives.get` 查询。`injected` 回执表示首段已绑定，执行结果以进度为准。仅发送文字的 A.E.B 版本需要先适配该字段。

A.E.B 手动同步目录时，在 `upper.capabilities.get` 中显式传入 `include_registered_actions: true`。可信 Control 连接收到 `registered_actions`，其中包含 V2 和旧版 Topic 动作的 ID 及当时的可用状态。该目录不包含 EX 动作提示词；空数组表示 EX 当前没有已注册的动作。

### 自然语言动作

在「决策 → 自然语言动作」填写兼容 Chat Completions 的服务地址、模型和认证方式。模型需支持 JSON 对象输出。选择这个供应商并启用 EX 后，A.E.B 可通过现有 `upper.steps.inject` 发送原有的 `text`，每段最多解析为 8 个有先后顺序的动作。EX 先校验该段的全部参数，再逐个按当前执行条件放行；失败、停止或执行状态不明时没有后续动作。执行进度仍通过 `upper.primitives.get` 查询。`injected` 不是执行成功。

在「动作」页可查看插件登记的动作、编辑提示词或恢复插件默认值。参数规则来自插件。输入示例运行「试解析」会使用已保存的模型配置和当前提示词草稿，只返回动作顺序和参数。插件修改动作说明、参数规则或默认提示词后，旧覆盖会保留记录并停止生效，直到重新保存。

动作页同时支持 V2 SDK 动作和旧版 Topic 动作。旧版没有设备完成回执，只能单独执行或作为整个批次的最后一步；EX 会重新检查插件、运行状态和必需的观测，然后发布到声明的 Topic。进度为 `published` 时表示已发布，设备是否完成仍未知。需要等待完成后再接下一步的动作应使用 V2。外部 `bridge.proposal.submit` 在决策模式下仍然禁用。

插件可通过 `create_primitive_provider(observations, registry)` 提供 `catalog`、`bind_structured(action)` 和 `execution_params(binding)`，并可选提供 `tool_definitions()`。绑定函数返回状态为 `ready` 的对象时必须给出该插件声明的 `action_id`；执行参数仍经 EX 原有动作准入检查。


## 通信

框架使用四条独立链路，职责不重叠：

| 链路         | 范围             | 用途              | 关键约束                                                   |
| ---------- | -------------- | --------------- | ------------------------------------------------------ |
| TopicBus   | 进程内            | 插件发布观测、状态、事实    | 带 `seq` 与 `ttl_ms`，每主题保留最近 50 条                        |
| ZeroMQ     | A.E.B ↔ AstrEX | 文字、音频、视觉三通道     | A.E.B 侧 ROUTER，EX 侧 DEALER，envelope `astrbotex-zmq` v1 |
| HTTP + SSE | 本机管理面          | 状态、插件、环境、备份、事件流 | `/api/v1/ex`，默认监听 `127.0.0.1`，需登录会话                 |
| ROS 2 DDS  | 机器人网络          | 传感器输入、控制输出      | 插件声明端口，QoS 预设，队列上限，control lane 要求 runtime 运行中         |

ZeroMQ 三个通道是独立背压域，不是单连接上的三个 topic：

| 通道       | 默认端口 | 主要方法                                                                                                          |
| -------- | ---: | ------------------------------------------------------------------------------------------------------------- |
| `text`   | 8766 | `interaction.message`、`interaction.reply`、`bridge.context.get`、`bridge.proposal.submit`、`vision.json.publish` |
| `audio`  | 8767 | `providers.status`、`stt.transcribe`、`tts.synthesize`                                                          |
| `vision` | 8768 | `vision.jpeg.publish`、`vision.status`                                                                         |

视觉数据分两路：检测结果以 JSON 走 8766，JPEG 原始字节走 8768 的二进制帧，各自独立缓冲。默认上限为文字 8 MiB、音频 25 MiB、视觉 64 MiB，部署时以双方较小值为准。

ROS 2 侧不引入私有消息协议。插件在 `ros2.ports` 中声明消息类型、默认 topic、QoS 预设、队列上限与执行通道，框架使用 rclpy 创建标准节点。`execution_lane` 取 `sensor` / `general` / `control`，控制端口默认要求 runtime 处于运行状态。

## 兼容性

核心层不假设机体形态，差异集中在插件中。

| 平台组合                                                | 部署形态                | 记录在案的验收                                             |
| --------------------------------------------------- | ------------------- | --------------------------------------------------- |
| Windows x64                                         | 普通模式 + Dashboard 联调 | 2026-11-03 全套 968 项：967 通过、1 项环境跳过                  |
| JetMax（Ubuntu / Python 3.10 / Humble / Cyclone DDS） | 原生部署，host 网络        | 2026-11-03 全套 968 项全通过；Domain 0/73/74 各 2 轮无旁路观察者验收 |
| Ubuntu 24.04 / amd64 / Jazzy / Python 3.12          | Docker              | 2026-09-24 131 项通过；QoS 修复后 5 项原生用例复验                |
| 香橙派（Ubuntu 22.04 / arm64 / Humble）                  | Docker 镜像，host 网络   | 2026-09-24 131 项通过；宿主机节点与容器示例双向收发                   |

两组数字范围不同：131 项是 2026-09-24 的 ROS 2 框架交付轮，968 项是 2026-11-03 的全量验收。不可相加，也不代表当前 HEAD 的测试数量。来源见 [docs/ROS2-ACCEPTANCE.md](docs/ROS2-ACCEPTANCE.md) 与 [acceptance/ros-diagnostics/jetmax-20261103/REPORT.md](acceptance/ros-diagnostics/jetmax-20261103/REPORT.md)。

JetMax 现场另有一组本机通信配置模板 `deploy/ros2/jetmax-local/`（Domain 0 + localhost only + Cyclone），2026-10-30 单机验证，不自动启用，不可跨现场照抄。

部署要点：

- amd64 与 arm64 分别构建，不跨架构复制 `ros_interfaces/install`。
- ROS 发行版由基础镜像的 `ROS_DISTRO` 决定，接口包与 entrypoint 同步。
- 现场私有消息包通过 `ASTRBOTEX_ROS_OVERLAY` 只读挂载，网页只做检查，不执行 apt / pip / colcon。
- 跨机部署时 `ROS_DOMAIN_ID`、网卡、防火墙与 RMW 配置必须与对端一致，且两端 RMW 实现相同。

## 目录结构

```text
AstrEX/
  astrbot_ex/
    core/            运行时、插件管理、感知融合、安全、备份、HTTP 服务
      decision/      决策后端（mock / jev / laya）、配置、停止证明
      environments/  ROS 2 环境、端口契约、诊断
    interfaces/      插件能力边界
    profiles/        随包任务场景
  dashboard/         Web 运维界面
  plugins/           六类插件目录（当前仅内置 YOLO）
  examples/ros2_echo ROS 2 端口收发示例
  ros_interfaces/    Target 示例消息包
  deploy/            部署模板与现场配置
  docs/              设计、契约、验收记录
  scripts/           启动与验证脚本
  tests/             单元测试
```

## 开发与测试

### 运行测试

在本仓库根运行保留的单元测试：

```powershell
python -B -m unittest discover -s tests -t . -v
```

当前单元测试覆盖核心运行时、插件系统、安全检查、感知融合、交互链路、备份恢复等功能模块。系统组合、ROS 和评估测试迁至独立 [AstrBotVLA-tests](https://github.com/Steven-Wang-120/AstrBotVLA-tests) 仓库；测试驱动命名空间为 `validation_drivers`。从其根目录运行严格验收（显式指定两个独立功能仓库）：

```powershell
python -B run_validation.py ex-offline --ex-checkout ../ex --aeb-checkout ../aeb
```

精确提交锁、开发态 `--allow-dirty`、离线 Host 镜像与 native ROS 的使用见该仓库 README；没有 ROS 的 skip 不计入验收。

### API 文档

详细的 HTTP API 接口、ZeroMQ 协议、插件开发规范、配置参数说明见 `TECHNICAL.md`。该文档与当前代码版本保持同步，包含完整的接口契约和实现机制说明。


## 已知限制

- 内置插件仅有 YOLO 与 `ros2_echo` 示例，真实机体插件需自行开发。旧 EXplugin 中的实现已归档，可作参考但不保证可直接部署。
- 缺少 `rclpy` 与真实 DDS 的环境（Windows、mock）只能得到 `NOT_RUN`，单元测试通过不等于 ROS 通信通过。
- 感知以同步 provider 读取为主；异步感知主题、稳定 track ID、VLM 快照工具尚未实现。
- Laya 后端权重固定，训练数据覆盖英文合成业务工作流，机器人任务泛化需自行验证。
- 实例快照只包含 `profiles` 与 `plugins`，不含源码、ROS 二进制或镜像。
- 管理 HTTP 默认只监听 loopback。直接使用设备 IP 需显式配置 `ASTRBOTEX_HOST` 与 `ASTRBOTEX_MANAGEMENT_ORIGIN`，不接受 `0.0.0.0`。


## 文档

| 主题 | 文档 |
|---|---|
| HTTP API、ZeroMQ 契约、配置项、运行循环 | [TECHNICAL.md](TECHNICAL.md) |
| 插件清单语法、能力槽、pub/sub 约定 | [插件系统规范](README_AstrEX插件系统规范.md) |
| ROS 2 端口声明、队列、停止钩子、诊断 API | [docs/ROS2-SDK.md](docs/ROS2-SDK.md) |
| 原生 / Docker 部署、预检、网络与 RMW | [docs/ROS2-DEPLOYMENT.md](docs/ROS2-DEPLOYMENT.md) |
| 任务时限、停止证明与重规划 | [docs/TASK-ATTEMPT-RECOVERY.md](docs/TASK-ATTEMPT-RECOVERY.md) |
| 决策契约、候选目录、低置信拒绝 | [docs/DECISION-CONTRACT.md](docs/DECISION-CONTRACT.md) |
| Laya 后端身份、权重、owned / external | [docs/B07-LAYA-BACKEND.md](docs/B07-LAYA-BACKEND.md) |
| 决策管理启停、完整停止证明 | [docs/B08-DECISION-MANAGEMENT.md](docs/B08-DECISION-MANAGEMENT.md) |
| 验收记录与结果等级 | [docs/ROS2-ACCEPTANCE.md](docs/ROS2-ACCEPTANCE.md)、[docs/B02-ACCEPTANCE-MATRIX.md](docs/B02-ACCEPTANCE-MATRIX.md) |

## 相关项目

| 仓库 | 角色 |
|---|---|
| `AstrBot-latest` | 消息平台、LLM/VLM 接入、工具系统 |
| `A.E.B` | AstrBot 侧桥接插件，管理 HostTask 与 ZeroMQ 通道 |
| `EXplugin` | 旧设备插件集合，已归档，仅作实现参考 |
| `astrex-yolo` | YOLO 分割插件与 A.E.B 标记桥接 |
| `AstrBotVLA-tests` | 跨仓系统验收 |

## 使用与分发

本仓库不开源，未附带开源许可证。使用与分发请联系作者。

---

旧版 README 见 [README.legacy.md](README.legacy.md)。
