# 导航与靠台

导航目标包含 frame_id（map 或 odom）、x_m、y_m、yaw_rad；xy_tolerance_m 与 yaw_tolerance_rad 限定接受误差，timeout_ms 限定时长。靠台需 station_ref、standoff_m、max_align_error_m 和 timeout_ms，并有可信局部观测。靠台端口等待 B07 确认，目录中的声明不能创建该端点。
臂体必须处于已确认收纳姿态，转台锁定，里程计新鲜且 Nav2 活动。核验是否允许持物移动。到达后依据测量确认停稳，重新采集桌面观测后才能切换到臂体动作。
