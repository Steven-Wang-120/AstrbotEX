# 接近目标

target_ref 必须完整引用同相机、同代次的已有目标。approach_mode 选择 visual_servo 或 calibrated_pose，按 clearance_m 保留经标定允许的距离，以 timeout_ms 为期限。核对深度、坐标系、工作域和路径，目标失效时等待新的明确目标。
结束时结合原目标的新鲜证据和 profile 误差阈值核验对准。接近过程不能改换目标或现场重写标定。
