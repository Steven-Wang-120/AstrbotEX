# 麦轮底盘

定时速度动作以 vx_mps、vy_mps 指定前向和横向线速度（m/s），以 wz_rps 指定角速度（rad/s），以 duration_ms 限定时长。require_odom_feedback 固定为 true，必须有可信里程计和停障条件。相对位移在 base_link 下给出 dx_m、dy_m、dyaw_rad、max_speed_mps 及 timeout_ms。不得积分指令充作里程计。
先收纳臂体、锁定转台，再确认持物行驶条件、速度和制动范围。根据实际里程计与停车证据核验结果。动臂前须取得停稳后新采的观测。
