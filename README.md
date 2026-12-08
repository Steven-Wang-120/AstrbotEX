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

## 特性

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

Dashboard 与 HTTP 服务共用端口，管理接口默认只监听 loopback，需要管理凭据。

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

## 通信

框架使用四条独立链路，职责不重叠：

| 链路         | 范围             | 用途              | 关键约束                                                   |
| ---------- | -------------- | --------------- | ------------------------------------------------------ |
| TopicBus   | 进程内            | 插件发布观测、状态、事实    | 带 `seq` 与 `ttl_ms`，每主题保留最近 50 条                        |
| ZeroMQ     | A.E.B ↔ AstrEX | 文字、音频、视觉三通道     | A.E.B 侧 ROUTER，EX 侧 DEALER，envelope `astrbotex-zmq` v1 |
| HTTP + SSE | 本机管理面          | 状态、插件、环境、备份、事件流 | `/api/v1/ex`，默认监听 `127.0.0.1`，需 Bearer                 |
| ROS 2 DDS  | 机器人网络          | 传感器输入、控制输出      | 插件声明端口，QoS 预设，队列上限，control lane 要求 runtime 运行中         |

ZeroMQ 三个通道是独立背压域，不是单连接上的三个 topic：

| 通道       | 默认端口 | 主要方法                                                                                                          |
| -------- | ---: | ------------------------------------------------------------------------------------------------------------- |
| `text`   | 8766 | `interaction.message`、`interaction.reply`、`bridge.context.get`、`bridge.proposal.submit`、`vision.json.publish` |
| `audio`  | 8767 | `providers.status`、`stt.transcribe`、`tts.synthesize`                                                          |
| `vision` | 8768 | `vision.jpeg.publish`、`vision.status`                                                                         |

视觉数据分两路：检测结果以 JSON 走 8766，JPEG 原始字节走 8768 的二进制帧，各自独立缓冲。默认上限为文字 8 MiB、音频 25 MiB、视觉 64 MiB，部署时以双方较小值为准。

ROS 2 侧不引入私有消息协议。插件在 `ros2.ports` 中声明消息类型、默认 topic、QoS 预设、队列上限与执行通道，框架使用 rclpy 创建标准节点。`execution_lane` 取 `sensor` / `general` / `control`，控制端口默认要求 runtime 处于运行状态。

## 对话子系统（可选）

仓库另含一套独立的对话子系统（`astrbot_ex/core/chat`）：设备身份、HTTPS 加密邮箱、内置 OneBot11 协议端，用于把 EX bot 接到 AstrBot 或其他 Agent。默认不启用，普通聊天不需要启动运动 runtime。

安装可选依赖 `.[chat,chat-dev]` 后可运行 `python -m astrbot_ex.core.chat --demo`。chat 依赖要求 Python 3.11 及以上，基础框架仍是 3.10+。协议子集与未实现项见 [docs/chat/README.md](docs/chat/README.md) 与 [CHAT\_CONTRACT.md](docs/chat/CHAT_CONTRACT.md)。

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
      chat/          聊天与消息链路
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

```bash
python -B -m unittest discover -s tests -t . -v
```

无 ROS 环境会 skip 真实 ROS 用例，skip 不计入通过。跨仓系统验收在 [AstrBotVLA-tests](https://github.com/Steven-Wang-120/AstrBotVLA-tests) 中运行，使用 `validation_drivers` 命名空间，不在本仓库。

新增能力前需明确归属层级：高层语言推理、本地任务执行、设备适配或硬实时控制。跨层直接调用会破坏现有契约。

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
