# B03 第一步：Client 调用合同

日期：2026-11-29。基于 PR7 固定提交 `6fc2ebce7471e46016843ee10ee4f6ebd1993d6d`。

本步交付请求类型、验证器、客户端接入点和错误语义。真实父授权与持久段库尚未接通，**受控入口默认拒绝发送**。测试使用进程内假控制端，没有部署或操作机械臂。

## 怎样调用

继续通过 `context.ros.action_client(port_id)` 取得 EX 管理的客户端，新增调用为：

```python
ref = client.send_controlled_goal(ControlledGoalRequest(
    parent_authorization=authorization,
    segment_id="move-1",
    goal=goal,
    deadline=Deadline(monotonic_ns=deadline_ns, session_id=session_id),
))
```

合同类型位于 `astrbot_ex.core.environments.command_contract`。

| 输入 | 约定 |
|---|---|
| 父授权 | 由后续 EX 执行框架接线提供。任务编号、普通字典或布尔值都不能充当授权。私有 Python 名称本身不构成安全边界。 |
| 子段编号 | 同一父命令下稳定、唯一，重复提交沿用原编号。允许 1–64 个字母、数字及 `_.:-`，首字符为字母或数字。 |
| Goal | 声明类型的原生参数对象。SDK 固定一份独占副本，用于规范摘要、准备记录和入队。 |
| 截止时间 | 当前会话的单调时钟绝对时间；不接受跨会话期限。硬件运动时长和端口响应超时分别处理。 |

目标编号由 B03 按父命令和子段身份确定。确定编号不等于已经持久保存，也不允许状态不明时换编号重做运动。

## 已落实的规则

- 请求校验失败、验证器未接、段库未接或写入失败，均以 `CommandContractError` 明确拒绝，不降级走旧发送入口。
- 参数摘要包含类型和规范化字段值；不使用对象地址作为摘要。不支持或无效的字段明确拒绝。
- 准备记录保留原端点、接口类型、环境代次和绑定代次。恢复不能用可能已改变的当前端口配置代替原绑定。
- 段库接点区分 `created`、`existing`、`conflict`。本步遇到已有段返回 `segment_already_recorded` 并拒绝再次入队；复用原记录继续跟踪由后续段库与恢复阶段实现。
- `ref.snapshot()` 读取实际操作状态，`server_reply` 区分 `none`、`accepted`、`rejected`；`done` 仅表示这次操作的通信状态。`result()`、`take_feedback()`、`cancel()` 委托原操作。
- 接纳、结果、取消回执与物理停稳含义不同。客户端不伪造停止证明。

常见错误包括 `missing_parent_authorization`、`invalid_parent_authorization`、`invalid_segment_id`、`goal_type_unavailable`、`goal_not_serializable`、`deadline_expired`、`authorization_verifier_unwired`、`segment_store_unwired`、`segment_store_write_failed`、`segment_already_recorded` 和 `segment_identity_conflict`。

## 下一步接什么

1. 由 Dispatcher、ActionService 和 ActionLedger 的受信装配层提供真实父授权、撤销与资源核查；实际外发前再次复核。
2. 实现持久段库，先可靠保存原编号和发送意图，再允许发送；重复提交查询原记录。
3. 修复超时、迟到接纳、取消重试及断线重启恢复。当前原生运行期仍沿用 PR7，不代表这些缺口已解决。

控制端 v0.3.0 的实际消息 ABI、接口包加载来源和物理停止条件，仍需后续只读联调核对。

父命令、资源与终态继续由 ActionLedger 和 EX 执行框架管理。B04 提供观测，EX 主干统一提交终态快照；故障记账不等待未来传感数据。

旧 `send_goal(goal)` 保留为 PR7 旧能力，尚不具备上述正式 B03 授权与持久化保证。不能据此宣称只改配置即可完成迁移。
