# 0.3.0控制端来源与B03对齐边界

设备上取得的source.tar.gz为22份文件，SHA256 fad64dc85f93f637c76bfb2ae1b8af2474ae9675987873a9568b56f0ed0f3c71。逐文件与/home/jetmax/astrex/jetmax-control/releases/0.3.0-0d2cb7b/src一致。两个package.xml标记0.3.0；目录名中的0d2cb7b不是完整上游提交的独立证明。本次源归档不包含EX实际owner插件及其测试。

## 源码事实

- 仍为三个MoveServoRaw和一个SetGripperAngle。前三个参数是绝对target_raw和硬件duration_ms；夹爪是绝对target_deg，不是米制开度或实测角度。
- JointState在0.2.0会话ID基础上增加tolerance_raw、write_started_ns、write_finished_ns。Action的反馈和结果嵌套该消息，客户端与服务端须用同版生成接口。
- 写入时间来自主机单调时钟，结束时间证明调用返回，不证明物理停稳；传感器硬件采样时间仍不可用。
- 臂体target_observed只证明有效raw回读进入容差和保持窗。夹爪command_written只证明PWM调用正常返回，measured_angle_valid=false，未知角度为NaN。
- 同关节busy拒绝，不排队或替换；跨关节可同时活动，总线访问由一个SharedSession工作线程串行执行。
- Action cancel只针对原Goal。StopJoint只确认异步受理，不能把ACK当物理停止。此版physical_stop_confirmed始终为false。
- ActionServer源码result_timeout=60，节点重启不恢复旧Goal；实际保留/遗忘、现场断线和停稳仍须分层验证。

## 本次验证方法

独立目录work/controller_ws从该归档构建，BUILD_TESTING=OFF，因为部署源归档没有上游test目录；不能把构建当colcon测试通过。原生验收另使用真实Humble、实际生成类型及EX客户端/授权/段库，先在域89和localhost only下执行内存控制端，再执行实际0.3.0四节点+字面FakeBackend。实际硬件服务不替换。

2026-12-01只读核实：旧jetmax-joints-20261127安装目录接口仍标0.1.0；jetmax-control/current指向的独立目录标0.3.0。既有joint_nodes进程仍带旧安装前缀。不能仅凭current目录存在就宣称现有运行驱动已升级；后续须核实际加载来源和只读观测。

真实owner迁移、正式应用接线、多目标停车证明、B04可信源及AEB实际宿主联调继续保留；不得把SDK/假后端通过写成全流程或物理验收通过。
