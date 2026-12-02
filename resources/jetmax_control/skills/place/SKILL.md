# 放置

明确目的地后提交 destination_region_ref 或 destination_pose，两者只能填一个。位姿含 frame_id 及以米计的 x_m、y_m、z_m 和以弧度计的 yaw_rad。release_deg 必须是已配置的安全释放 PWM 角。缺少用户指定的目的地时返回 need_intent。
先验证持物证据、放置路径及目标区域，再执行已获准的释放。取消不得自动松爪；核验物体已释放并实际位于指定区域。
