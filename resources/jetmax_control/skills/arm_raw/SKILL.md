# 单关节 raw 目标

给出 arm_base、arm_shoulder 或 arm_elbow 中的一个关节，以 target_raw 指定绝对原始刻度，以 duration_ms 指定毫秒。动作 schema 规定协议范围，冻结的关节 profile 再限定当前有效范围。相对目标使用新鲜实测回读计算，无标定时不能把角度换算成 raw。
用同一关节的新鲜位置及 profile 容差核验终点。底盘刚停稳时，先取得停稳后的新观测。
