# EX 聊天与通信连接

EX 的 OneBot11 连接统一在第 05「连接」页管理。第 09「聊天」页保留机器人身份、好友审批与消息调试，并提供跳转到连接页的按钮。现用 AstrBot 反向连接会直接出现在连接列表，无需重新填写。

## 配置方法

新增 WebSocket 服务器或客户端，在「功能选择」中选择「通信（OneBot11）」，继续填写原有地址、端口、握手路径及访问令牌，保存并启用。

| 连接类型 | 通信模式下的行为 |
| --- | --- |
| WebSocket 服务器 | EX 监听端口，AstrBot 主动连接；此端口自动处理 OneBot11 API 并推送聊天事件 |
| WebSocket 客户端 | EX 主动连接 AstrBot 的 OneBot11 反向 WebSocket 服务 |
| 原始消息 | 保持普通 WebSocket 行为，不进入机器人聊天协议 |

服务器默认根路径 `/` 同时收发 API 与事件，`/api` 仅 API，`/event` 仅事件。设置握手路径 `/onebot` 后，对应路径为 `/onebot`、`/onebot/api` 和 `/onebot/event`。访问令牌必填；状态与轮询不返回通信令牌，编辑时留空保留原值。心跳为 OneBot11 协议心跳，0 表示关闭。反向连接使用独立的重连间隔。

在通信模式下，连接详情展示对端数、API 调用数与事件数，隐藏普通原始消息发送框。手动聊天和附件调试在第 09 页进行。修改表单后再切换启用状态，将与配置一起保存，避免先用旧端口启动。端口冲突会保留草稿并尝试恢复原运行连接。

Docker 内监听 `127.0.0.1` 仅容器自身可达。同网络 AstrBot 访问 EX 服务器时，监听 `0.0.0.0`，AstrBot 使用 `ws://astrbotex:端口/路径`；宿主机访问还需映射该端口。反向 WebSocket 不需要新增 EX 入站端口映射。页面不修改 Docker 或系统防火墙。

## 管理凭据与刷新

聊天页未认证时展示「先应用管理凭据」，不发起受保护的数据轮询，也不把未读取状态显示为错误或零个协议端。输入并应用页面顶部管理凭据后自动读取状态。刷新、无效凭据和重新认证都会清理旧身份与调试状态。

管理凭据仅保存在页面内存，刷新后仍须重新输入；后台 OneBot11 连接继续运行。管理凭据和通信访问令牌分别使用。

## 实现与兼容

`CommunicationConnections` 为既有 `ConnectionManager` 增加 OneBot11 视图与操作适配。普通 WebSocket 和 ZeroMQ 继续由原管理器处理；通信端由现有 `OneBotNetwork` 唯一持有配置、socket 生命周期与事件检查点。

统一管理 API 沿用 `/api/v1/ex/connections` 及其详情、start、stop、send、types 路由。通信配置使用 `config.channel = "communication"`，返回的连接 ID 为 `onebot:<协议端 ID>`。普通 WebSocket 切换为通信时，停止原监听，再创建协议端并移除普通连接记录；失败时尝试恢复原连接。切回原始消息时反向转移持有方。调用方须使用保存响应返回的连接 ID。通信端拒绝原始 `send`，以免将任意数据注入机器人协议。

旧管理 API `/api/v1/ex/chat/onebot` 保留兼容；两组接口读写同一协议端，不创建第二套监听或重复事件流。此前创建的 HTTP API 协议端仍能在连接列表中管理。聊天未启用时，普通连接管理器拒绝「通信」配置，避免静默退回原始 WebSocket。

持久化仍为 `chat/onebot-network.json` 与 `chat/onebot-cursors.json`。未保存时兼容原环境变量；保存后以文件为准。现有 `legacy-reverse` ID 与事件检查点保持接续。配置文件中的令牌不进入状态响应。聊天 SQLite 仍为 v3，没有数据库迁移。

本次范围为 EX 聊天、必要的连接页接入及相关管理 API；astrC、AstrBot、A.E.B 和运动 runtime 未修改。协议实现沿用 EX 自有服务，不引入 NapCat 的 QQ 依赖。参考路径与原有 OneBot11 网络实现见 Git 历史及此前验收记录。

## 验证与本机部署（2026-11-16）

本机镜像为 `local/astrbotex:communication-20261116`。已在 EX 停止时完整备份并逐文件校验数据，然后只重建 EX。原 AstrBot 反向连接在线；数据库 quick_check 为 ok，版本仍为 v3；身份、凭据与原表行数校验通过，其他三个服务未重建。三个持久 compose 入口均更新到同一镜像与留存构建目录。

待部署 Linux 镜像内，聊天、连接、管理 API、provider 及交互回归共 149 项、62 个子测试通过。新增真实 socket 测试覆盖统一连接 API 鉴权、自定义路径、正反向 WS、API echo、聊天事件、令牌保留、源配置转移、回滚与环境变量兼容。Chromium 使用隔离合成数据覆盖 9 个流程，检查 1440px 和 390px 布局；现用服务另做只读核验。

验收记录：[浏览器](acceptance/20261116/communication-ui.json)、[镜像回归](acceptance/20261116/communication-backend.json)、[部署](acceptance/20261116/communication-deployed.json)、[现用服务](acceptance/20261116/communication-smoke.json)。报告不含真实聊天、私钥或令牌。备份与回退位置保存在本机部署工作目录，不加入仓库。
