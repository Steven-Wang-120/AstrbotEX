# Linux R1更新

1654项软件和12项真实Humble假后端通过。以下流程图文仍适用，正式启动/实际插件/联合停车与现场项按CURRENT_STATE.md。

# B03全流程及接续位置

上层/AEB提交 → EX可信任务、父命令与资源登记 → owner形成子段 → B03固定参数和原UUID并持久化 → 最后授权守卫 → EX共享ROS节点发送 → 原目标反馈/结果及状态订阅 → B04提供观测 → EX提交父终态/资源/快照/事件 → 上层查询、去重和补查。

| 环节 | 入口 | 已有依据 | 继续工作 |
|---|---|---|---|
| 上层/AEB | repo/astrbot_ex/core/step_input.py；reference/aeb_client | EX侧upper测试、独立AEB源码 | 实际peer/route/session/control、submit回执、query/cancel和补查 |
| EX父命令 | actions/service.py、dispatcher.py、ledger.py | 真实授权/资源/持久事件测试 | 正式启动生命周期和真实版本接合，不由业务代码开门 |
| owner和声明 | core/local_plugins.py、actions/authorization.py；jetmax_joint参照 | 声明/绑定/期限校验 | 实际控制插件迁移、必需段和参数换算 |
| 发送前保存 | actions/segments.py、environments/command_contract.py | 写前提交、防重复、崩溃窗口 | Linux存储和断电范围另验 |
| 原生通信 | environments/plugin_api.py、ros2/adapter.py | 原参数复制、UUID、门与锁序模拟 | 真rclpy/typesupport、共享node/executor和隔离fake server |
| 运行/恢复 | environments/target_registry.py、recovery.py、ros2/recovery_transport.py | 迟到事实、原目标取消/查询、两次冷恢复 | 实际驱动身份、重启、遗忘、保留期 |
| B04 | decision/observations.py、goal_manager.py、service.py及worldstate参照 | 上下文观测和快照降级测试 | 原始状态/视觉、采样/回包时间、epoch、NaN和过期 |
| 终态/快照 | actions/snapshots.py、ledger.py、dispatcher.py | schema 2同事务引用、缺失和不可变快照 | 真实B04来源与跨层查询，故障不等未来数据 |
| 停止/资源 | 原目标取消、stop proof与恢复处置 | ACK/父终态不证明停稳，部分证明不放行 | 联合目标证明与逐段处置、实际物理证据 |

表中相对模块路径均在repo/astrbot_ex/core/下，完整代码以实际目录为准。

## 启动、取消和恢复

- 启动先核可信声明/版本、恢复父账本及全状态段记录、核查原目标/资源，再由EX独立判断能否开放新任务。插件和B04不提交父终态、不开放执行门。
- 取消先撤销后续发送，可靠保存取消尝试，再按原UUID取消；取消ACK只结束本次等待，仍继续跟踪原结果。
- 故障/超时立即提交终态和缺失快照，未知资源保留；不为补齐快照等待新数据。父结束、协议终态、停稳和资源释放分开判断。
- 断线/重启先查原UUID，查不到不证明未发生；不换号补发、不清账本、不回退执行事实。晚到结果追加，不改旧父终态/快照。

完整规范在specs/，当前合同在context/。A00/B01–B08/C01–C13提供全项目背景；本次接续是B03全流程和必需上游/B04接合，不代表擅自新增全部B05/B07任务或A/C实验。
