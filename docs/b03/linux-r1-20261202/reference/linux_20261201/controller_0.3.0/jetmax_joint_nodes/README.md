# JetMax 独立关节节点

四个 ROS 2 节点在一个进程内运行，共享一个 UART/GPIO/I²C 访问实例。硬件操作只由一个工作线程执行，ROS 回调不直接读写总线。

目标环境：Jetson Nano、Ubuntu 22.04、ROS 2 Humble、L4T 32.7.6。电脑上的 ROS 2 Jazzy 用于构建和离线测试。当前包不包含 EX、JEV、视觉闭环、CBF 或运动学换算。

## 0.3.0 接口变更

本版增加关节容差和每个 Goal 的主机单调时钟写入起止时间。消息和两个 Action 的客户端及服务端需要从同一版本重新构建。

## 0.2.0 接口变更

`JointState` 新增 `session_id`：每次创建共享硬件会话时生成一个 UUID，四个节点的状态、Action 反馈及结果使用同一个值。重启节点进程会产生新值，客户端据此使旧命令基线失效，将未决命令保留为未知且不重放。它表示驱动会话，不表示硬件采样时间，也不冒充 DDS 发布者 GID。

这次修改改变了 ROS 消息定义及包含它的 Action 类型。机器人和客户端必须从同一版源码重建 `jetmax_joint_interfaces`、`jetmax_joint_nodes`，并重新加载对应安装环境；不能混用 0.1.0 生成的类型。新 EX 适配器拒绝缺少有效 `session_id` 的真实控制状态，旧节点未升级时不能启用新控制入口。本地构建不更新机器人现有部署。

## 接口与单位

所有路径以 `/jetmax_hw/` 开头。

| 节点 | 硬件 | Action | Goal |
|---|---|---|---|
| `arm_base` | 总线 ID1 | `arm_base/move`，`MoveServoRaw` | `target_raw`：绝对原始刻度；`duration_ms`：运动时间 |
| `arm_shoulder` | 总线 ID2 | `arm_shoulder/move`，`MoveServoRaw` | 同上 |
| `arm_elbow` | 总线 ID3 | `arm_elbow/move`，`MoveServoRaw` | 同上 |
| `gripper` | PWM2 | `gripper/set_angle`，`SetGripperAngle` | `target_deg`：绝对 PWM 命令角度 |

每个节点还提供 `<节点>/state` Topic 和 `<节点>/stop` Service。所有类型位于 `jetmax_joint_interfaces`。

ID1/2/3 已通过目视点动对应到底座转台、大臂、小臂。PWM2 命令增大为向内夹，减小为向外开。这里的底座是机械臂转台，不是移动底盘。PWM1、M1/M2/M3 不提供入口。

同一关节忙时拒绝新目标，不排队、不替换。不同关节可以并行运动；总线事务仍按顺序发送，不保证同时起动。首版仅支持绝对目标。

## 状态与结果

- 臂体 `position_raw` 来自舵机位置寄存器，只有 `feedback_valid=true` 时可作为当前反馈。没有有效值时数值字段的零是占位，不是位置零点。
- `received_at` 是主机收包的系统时间；新鲜度和期限由单调时钟计算。没有硬件采样时间戳，`query_duration_ms` 和 `receipt_age_ms` 均不等于传感器数据年龄。协议没有事务编号，极晚到达的同 ID 同类型回包无法完全辨别。
- 臂体只有在写入后取得连续有效回读、在容差内保持配置的窗口时返回 `target_observed`。它表示原始位置到达目标窗口，不证明整机任务成功、角度已标定或物体被抓住。
- 夹爪返回 `command_written`，只证明 PWM2 写入调用正常结束。板端使用整数角度，浮点目标取最近整数；`last_written_deg` 给出实际写入值。夹爪无真实角度、开度或力反馈；相应有效性为 false，未知浮点值为 NaN。
- `command_written`、`target_raw/target_deg`、`last_written_deg` 都是命令信息，不作为实测状态。没有向标准弧度 `JointState` 或米制 `GripperCommand` 填入原始量。
- 错误结果包括 `timeout`、`feedback_lost`、`io_error`、`shutdown`。ROS 拒绝 Goal 时会在节点日志注明原因；不会夹紧到范围边界后继续执行。

取消仅作用于该关节。`stop` 响应只确认请求受理，随后查询 `state.stop_state`：

| 状态 | 含义 |
|---|---|
| `withdrawn_before_write` | 尚未开始写入的目标已经撤销 |
| `requested` | 臂体停止帧等待发送 |
| `stop_written_unconfirmed` | 停止帧写入完成，物理停止尚未确认 |
| `write_failed` | 停止帧写入失败或结果不确定 |
| `physical_stop_unsupported` | PWM2 无独立、已验证的物理停止接口 |

`physical_stop_confirmed` 在本版始终为 false，缓慢漂移不能被停止帧或短时间窗口掩盖。停止不卸力、不松爪。PWM2 已写入的目标可能继续执行；取消无法撤回进入驱动的写入。显式 `stop` 服务终止活动 Goal 时，ROS 状态为 ABORTED、业务结果为 `cancelled`；通过 Action 取消时为 CANCELED。

客户端掉线不自动等于取消，正在执行的有限目标受本地期限管理；需要停止时使用取消或 `stop`。重连只查询结果，结果不确定时不能重发运动。节点重启不恢复旧 Goal。UART/I²C 写入超时会锁定整个会话，不自动重试；Python 不能撤回卡在内核中的 I²C 调用，也不会为它再开一个写入线程。

## 构建与离线试用

只选择这两个包构建，避免加载现有仿真控制入口。使用系统 Python，不使用 conda Python。以下命令从仓库根目录开始；Nano 上将 Jazzy 的环境文件换为 `/opt/ros/humble/setup.bash`：

```bash
cd ros2_ws
source /opt/ros/jazzy/setup.bash
colcon build --packages-select jetmax_joint_interfaces jetmax_joint_nodes \
  --cmake-args -DPython3_EXECUTABLE=/usr/bin/python3
source install/setup.bash
export ROS_DOMAIN_ID=72
ros2 launch jetmax_joint_nodes joints.launch.py backend:=fake enable_control:=true
```

下面的数值只用于 `fake.yaml` 测试后端，不能作为真机范围。另开已加载同一安装目录且同为 domain 72 的终端：

```bash
ros2 node list
ros2 topic echo /jetmax_hw/arm_shoulder/state
ros2 action send_goal /jetmax_hw/arm_shoulder/move \
  jetmax_joint_interfaces/action/MoveServoRaw '{target_raw: 550, duration_ms: 1000}' --feedback
ros2 action send_goal /jetmax_hw/gripper/set_angle \
  jetmax_joint_interfaces/action/SetGripperAngle '{target_deg: 75.0}' --feedback
```

取消某个关节的当前 Goal，或用 `state.goal_id` 限定取消目标：

```bash
ros2 run jetmax_joint_nodes cancel_joint arm_shoulder
ros2 run jetmax_joint_nodes cancel_joint arm_shoulder --goal-id <state.goal_id>
ros2 service call /jetmax_hw/arm_shoulder/stop jetmax_joint_interfaces/srv/StopJoint '{}'
```

取消程序使用标准 Action 的 CancelGoal 服务，不需要新增 EX 客户端。每个 Action 保留结果 60 秒用于断连后的查询；超过缓存时间应报告结果未知，不能自动重发。

```bash
colcon test --packages-select jetmax_joint_interfaces jetmax_joint_nodes --event-handlers console_direct+
colcon test-result --verbose
```

测试执行真实 ROS 图和 Action 通信，底层为显式 fake。没有连接设备、升级系统或修改启动服务。

## 真机配置与后续验收

`real.yaml` 保存已有证据支持的接线和回读参数。UART 为 `/dev/ttyTHS1`、115200；方向为 Tegra GPIO 50/14（BCM17/27）；PWM2 为 I²C1、0x36、寄存器22。原生位置查询保持收发并行接收与校验回显的方式。本次已完成局部范围内的单关节实机验收；完整范围、负载与实机并行控制仍需后续验证。

默认 backend 为 real、控制关闭。导入模块不打开硬件；显式启动才申请设备，启动不回零、不输出初始位置。默认关闭控制时 `stop` 也不发送停止帧。先停止旧硬件控制进程，确保没有预先打开的 UART/I²C 使用者；TIOCEXCL 和会话锁不能阻止不遵守锁且已持有句柄的旧程序。

真机启动应使用 Nano 的 Humble 环境与重新编译的原生库。`fake.yaml` 带有测试标识，真实后端拒绝加载它。真机运动前需在独立配置中填入每关节确认过的 `limits`、原始位置 `tolerance_raw` 与 `settled_ms`；缺失时可继续回读，对应关节拒绝运动。PWM2 的角度限值也需确认。运动时间协议限制为 10–30000 ms；它不是确认过的整机速度范围。

本机测试不替代 Nano/Humble 构建、UART/IOCTL 兼容性、实际位置回读、并行运动及取消/停止验收。不自动部署、启用自启动或把历史整卡备份中的配置写回设备。
