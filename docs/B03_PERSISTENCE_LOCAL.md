# B03 ① 本地持久化实现

本地施工目录为B03并行工作区下的 `01_persistence/repo`，基于PR7 6fc2ebc加已保留的20文件基线。不是原始EX仓库部署，也没有启动ROS或机械臂。

## 行为

- `command_contract.py`的v2记录保存19字段，包括规范参数原文、摘要、父/段、原UUID、历史端点和期限。task_id由真实TrustedContext和ActionLedger已提交task核对后发行，纳入授权完整性校验。
- `actions/segments.py`的SQLiteSegmentStore使用独立有界单写线程、WAL/FULL。Future成功发生在事务提交之后；异常、超时、排队满和故障都不能视为未发送证明。
- `submit_controlled`先在端口锁内冻结完整绑定，再在锁外验证和等待持久提交，重锁复核后才入队。补偿记录也在锁外。重复段只复用相同原操作；原操作已不存在时返回segment_reference_unavailable，不另发运动。
- 原生发送在父授权最终守卫内读取段库健康缓存。故障、关闭或阻塞时，不进入原生发送。父命令撤销与旧发送守卫保持同一临界区。
- 首次打开有历史段的库一律保持blocked，允许读取和恢复审计，拒绝新意图；待②的框架恢复协调器核对后处理。pending_review仅作诊断，不能直接开门。
- 协议结果确定、取消ACK、物理停稳是不同事实。矛盾协议结果追加审计并保持原结果，禁止覆盖；人工void保留操作者和原协议事实，不能生成停止证明。

## 受信处置

FrameworkRecoveryDispositionService仅由框架装配，不暴露给插件或HTTP。它真实加载原段及ActionLedger已提交的父/owner/task与证据，再以原revision通过私有writer原子写处置和审计，不提交父终态、不释放父资源、不开运动门。

父账本现有StopEvidence没有子段字段。首版保守接受：已提交stop_window，具备结构化scope，reference精确为原目标UUID，父owner/generation/task匹配。旧的无段范围或其他reference继续阻塞，不凭几个非空字符串放行。

control_node_terminal要求已提交原段确定协议结果及匹配的outcome revision；其真实控制端语义解释由②④衔接。ex_snapshot_stop额外需要框架持久snapshot_reader提供原parent/segment/UUID/owner/task和stop_evidence_ref映射，并再次核对父账本正向停止证明。⑤未提供真实读取器时该能力拒绝，不把测试模型当EX主干接线。

Python同进程不是安全沙箱；私有token和模块可见性用于维护框架API边界，不防恶意Python直接篡改进程。正常插件API没有持久库和受信处置能力。

## 验证与后续

本地测试覆盖真实段库、原子写、并发重复、跨页/页间插入与状态变化、审计CAS、真实SQLite写故障、超时后提交、端口重绑、最终发送守卫，以及四个os._exit子进程崩溃窗口。原生传输使用确定性测试适配器，不包含真实ROS通信或物理运动。

②继续实现跨端口寿命的原目标registry、迟到回调/取消/重启协调；③验收更全面故障模拟；④核实实际控制端；⑤接真实终态快照与上层流程。正式组合仍segment_store=None；本组完成不等于B03整体可部署。
