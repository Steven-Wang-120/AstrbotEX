# 查找目标

给出 target_query（类别、颜色或描述）、仅来自已配置安全序列的 scan_viewpoints_ref 及 max_duration_ms。先检查当前新鲜观测，再依配置顺序经过认可视点。不得输入任意扫角。寻找期间占用四项臂资源。
成功需要目标证据及其 camera_id、代次、流、帧、对象标识。全部必需视点均停稳、新帧与检测配对且没有命中时，返回 search_outcome=not_found、target_ref=null 和按扫描顺序冻结的 RGB 图片。多个候选返回 ambiguous。断流、旧帧、超时或取消返回 incomplete 和已完成的视点。历史图只供原会话复核。
