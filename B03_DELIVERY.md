# B03 Linux R1 完整交付（2026-12-02）

本分支保存 PR7 Client 基础上的完整 B03 实现、Linux/ROS 修补与验收资料。1654 项软件回归一次完整退出 0，12 项真实 Humble 隔离模拟验收和 41 项离线工具检查通过。**正式 EX 启动接线、实际控制插件迁移、联合停车证明及现场联调仍未完成。**

- 详细交付说明：[docs/B03_DELIVERY_20261202.md](docs/B03_DELIVERY_20261202.md)
- 当前状态：[CURRENT_STATE.md](docs/b03/linux-r1-20261202/CURRENT_STATE.md)
- 未完成与后续顺序：[NEXT_WORK.md](docs/b03/linux-r1-20261202/NEXT_WORK.md)
- 持久化 P01–P13 的已验证和未验证范围：[PERSISTENCE_VERIFICATION.md](docs/b03/linux-r1-20261202/PERSISTENCE_VERIFICATION.md)
- 完整原始交付包：[B03_FULLFLOW_20261202_LINUX_R1.zip](deliveries/b03/B03_FULLFLOW_20261202_LINUX_R1.zip)（7,859,100 字节）
- [ZIP SHA256](deliveries/b03/B03_FULLFLOW_20261202_LINUX_R1.zip.sha256)：`004769d89d61f5ac5cbea2ec1b186905e71d45394b6aec381a15ffee8d40e15e`

根目录为可审阅的 EX 完整源码；ZIP 额外保留全部①到⑤资料、22份规范、Gemini历史报告、冻结参考、早期失败与最新证据。ZIP 本身包含独立源码和 CHECK_PACKAGE.py，解压后可验证1458项文件哈希。展开到docs的便阅副本与原包各自保持来源，不对便阅副本运行原包校验脚本。

基线为 `6fc2ebce7471e46016843ee10ee4f6ebd1993d6d`；发布分支为 `codex/b03-linux-r1-20261202`，在 `Steven-Wang-120/AstrbotEX` 仓库内。此次没有合并或覆盖 main，没有部署或操作真实机械臂。
