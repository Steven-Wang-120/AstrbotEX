# 已验证JetMax目录的复验入口

这些命令对应现有独立工作区 /home/jetmax/b03-fullflow-20261201，不指向运行中的EX。先核CURRENT_STATE和源码哈希，仅在改动、失败或疑点需要时重跑。

软件整轮：

```bash
cd /home/jetmax/b03-fullflow-20261201/work/repo
/home/jetmax/b03-fullflow-20261201/venv/bin/python -E -B -X utf8 -m unittest discover -s tests -v
```

原生模拟验收：

```bash
source /opt/ros/humble/setup.bash
source /home/jetmax/b03-fullflow-20261201/work/controller_ws/install/local_setup.bash
export ROS_DOMAIN_ID=89 ROS_LOCALHOST_ONLY=1 RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
/home/jetmax/b03-fullflow-20261201/venv/bin/python -B -X utf8 /home/jetmax/b03-fullflow-20261201/tools/test_native_ros.py
```

原生脚本含原工作区固定路径；迁移到新Linux目录前需要适配并复核路径。它先检查测试域外来节点，再使用内存ActionServer和实际0.3.0节点的FakeBackend。两个接口/节点包必须来自同一份0.3.0源归档。不要省略ROS环境或给原生运行添加-E，否则无法载入rclpy；软件整轮使用-E隔离环境。

设备已存在的venv为Python 3.10，使用system-site-packages接入Humble；本轮仅在独立venv安装pyzmq 27.3.0和websockets 16.1。构建命令和包版本在evidence/linux_20261201/controller-build.json与源码事实报告；BUILD_TESTING=OFF并非上游测试通过。

本包linux_validation/recorded_tools及local_command_sources是实际执行记录，包含历史失败轮次和一次性防覆盖守卫，不能把全部脚本顺序执行当成安装流程。真实硬件Goal、服务替换与正式启用不包含在以上命令内。
