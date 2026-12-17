# AstrEX 技术文档

本文面向 AstrEX 的开发、集成与部署人员，记录当前代码中的接口契约、核心实现机制和配置项。项目定位、功能概览、启动方法与目录说明见 `README.md`，本文不重复这些入门内容。

> 行为依据：源码、测试与跨仓库契约。旧 runtime/profile 章节保留 legacy 技术背景；decision 模式见下文及 [Laya 协议](docs/B07-LAYA-BACKEND.md)、[管理/页面](docs/B08-DECISION-MANAGEMENT.md)。旧无版本接口仅兼容，新集成优先 `/api/v1/ex`；除登录相关端点外，所有 `/api/` 须有管理员会话，并校验已允许的 Host 和同源 Origin，不能按旧样例推断匿名访问。

## API 文档

### 1. HTTP 约定

- 默认服务地址：`http://127.0.0.1:8765`。
- 稳定接口前缀：`/api/v1/ex`。
- JSON 请求应使用 `Content-Type: application/json`。
- Dashboard 使用同一 HTTP 服务，并通过事件流获取运行事件。
- 部分接口仍提供 `/api/...` 无版本别名；这些路径仅用于兼容，不应作为新客户端的首选。
- `/api/v1/ex/llm/context`、`actions` 和 `proposal` 是 bridge 接口的 LLM 别名。

### 2. 运行时与事件

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/v1/ex/status` | 返回运行状态、世界状态、组件和最近活动摘要 |
| `GET` | `/api/v1/ex/events` | 返回运行事件；Dashboard 另使用 SSE 事件流 |
| `POST` | `/api/v1/ex/runtime/start` | 启动运行循环；仅允许从合适的非运行状态进入 |
| `POST` | `/api/v1/ex/runtime/stop` | 停止运行循环并释放当前技能/运动状态 |

运行时状态枚举为：

- `IDLE`：未执行任务。
- `RUNNING`：按 tick 推进任务。
- `PAUSED`：已暂停，可在满足条件时重新启动。
- `FAULT`：运行错误；核心会停止当前动作并记录故障。

### 3. 插件管理

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/v1/ex/plugins` | 列出已发现插件、能力、启用与运行状态 |
| `GET` | `/api/v1/ex/plugins/{plugin_id}` | 获取单个插件详情 |
| `POST` | `/api/v1/ex/plugins/upload` | 上传并安装插件 ZIP 包 |
| `POST` | `/api/v1/ex/plugins/{plugin_id}/enable` | 启用并加载插件 |
| `POST` | `/api/v1/ex/plugins/{plugin_id}/disable` | 停止并禁用插件 |
| `POST` | `/api/v1/ex/plugins/{plugin_id}/config` | 更新插件配置，受 manifest schema 约束 |
| `POST` | `/api/v1/ex/plugins/{plugin_id}/pubsub` | 更新发布/订阅启用状态 |
| `DELETE` | `/api/v1/ex/plugins/{plugin_id}` | 卸载插件 |
| `GET` | `/api/v1/ex/plugins/{plugin_id}/cover` | 获取插件封面资源 |
| `GET` | `/api/v1/ex/plugins/{plugin_id}/dashboard` | 获取插件 Dashboard 资源 |
| `GET` | `/api/v1/ex/pubsub/publishers` | 查询可用发布者和主题 |

插件身份、入口、能力、配置 schema、主题和动作均来自插件根目录的 `plugin.json`。仅实现 Python 方法而未在 manifest 中声明，不会使该方法自动成为可用动作。

### 4. 视觉源

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/v1/ex/vision/sources` | 列出视觉源及活动源 |
| `POST` | `/api/v1/ex/vision/sources` | 新建视觉源 |
| `PUT` | `/api/v1/ex/vision/sources/{source_id}` | 更新视觉源 |
| `DELETE` | `/api/v1/ex/vision/sources/{source_id}` | 删除视觉源 |
| `POST` | `/api/v1/ex/vision/sources/{source_id}/test` | 拉取一次数据并验证源配置 |
| `GET` | `/api/v1/ex/vision/active-source` | 查询当前活动源 |
| `POST` | `/api/v1/ex/vision/active-source` | 切换活动源 |
| `GET` | `/api/v1/ex/vision/latest` | 返回活动源的最新结果 |
| `POST` | `/api/v1/ex/vision/publish` | 发布视觉数据，必要时转发至视觉业务通道 |

视觉源当前支持 mock 和本地 HTTP 数据源。结果是否可用于决策还取决于源启用状态、响应时间、数据时间戳、过期阈值和最低置信度。

### 5. AstrBot Bridge

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/v1/ex/bridge/context` | 构建一次带 `context_id` 的现场上下文 |
| `GET` | `/api/v1/ex/bridge/actions` | 返回当前动作目录与参数 schema |
| `POST` | `/api/v1/ex/bridge/proposal` | 校验并分派高层动作提案 |

同义路径为 `/api/v1/ex/llm/context`、`/api/v1/ex/llm/actions` 和 `/api/v1/ex/llm/proposal`。

上下文由若干 observation block、动作目录、提案 schema 和 `context_id` 组成。一个 block 的关键字段包括：

| 字段 | 含义 |
|---|---|
| `block_id` | 本次上下文中的块标识 |
| `contract_id` | 数据契约标识，不是认证令牌 |
| `source_plugin` | 数据来源插件 |
| `topic` / `schema` | 数据主题或结构说明 |
| `seq` | 来源消息序号 |
| `timestamp` | 数据产生时间 |
| `ttl_ms` | 数据允许使用的时长 |
| `fresh` | 构建上下文时是否仍有效 |
| `payload` | 结构化观测内容 |

提案至少包含有效 `context_id` 和非空命令列表。每条命令指定已发布的 `action_id`、参数、原因，并可引用 observation block。服务端依次验证：

1. 上下文是否存在且未超过有效期。
2. 动作是否位于本次上下文的允许列表中。
3. 动作所有者是否与声明一致。
4. 当前运行状态是否满足动作要求。
5. 参数是否通过动作的 JSON Schema。
6. 必需 block 是否存在且新鲜。
7. 引用的 block 序号是否与本次上下文一致。

内置动作包括 `runtime.start.v1` 和 `runtime.stop.v1`。插件动作通过声明的命令主题发送给其所有者。

### 6. 交互接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/v1/ex/interaction/status` | 汇总传输、AstrBot、STT/TTS、麦克风和扬声器状态 |
| `POST` | `/api/v1/ex/interaction/message` | 提交文本消息至交互链路 |
| `POST` | `/api/v1/ex/interaction/stt` | 提交音频进行语音识别 |
| `POST` | `/api/v1/ex/interaction/tts` | 提交文本进行语音合成 |
| `POST` | `/api/v1/ex/interaction/reply` | 接收 AstrBot 回复并进入播报流程 |

STT/TTS 优先经已就绪的 ZeroMQ 音频业务连接调用；启用 provider 代理后可使用 HTTP 兼容路径。状态接口会区分业务连接是否就绪、AstrBot 是否可达、provider/proxy 是否可用，以及本地输入输出插件是否在线。

### 7. 连接管理

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/v1/ex/connections/types` | 返回可创建的连接类型及配置描述 |
| `GET` | `/api/v1/ex/connections` | 返回连接配置和运行状态 |
| `GET` | `/api/v1/ex/connections/business` | 返回 text/audio/vision 业务通道状态 |
| `POST` | `/api/v1/ex/connections` | 创建连接 |
| `PUT` | `/api/v1/ex/connections/{connection_id}` | 更新连接配置 |
| `DELETE` | `/api/v1/ex/connections/{connection_id}` | 删除连接 |
| `POST` | `/api/v1/ex/connections/{connection_id}/start` | 启动连接 |
| `POST` | `/api/v1/ex/connections/{connection_id}/stop` | 停止连接 |
| `POST` | `/api/v1/ex/connections/{connection_id}/send` | 通过指定连接发送诊断消息 |

### 8. ZeroMQ 契约

AstrBot 侧 A.E.B 使用 ROUTER socket，AstrEX 使用 DEALER peer。三个业务通道是独立的背压域：

| 通道 | 默认端口 | 当前业务方法 |
|---|---:|---|
| `text` | `8766` | `interaction.message`、`interaction.reply`、`transport.status`、`bridge.context.get`、`bridge.proposal.submit`、`runtime.status`、`vision.json.publish`、`vision.json.status` |
| `audio` | `8767` | `providers.status`、`stt.transcribe`、`tts.synthesize` |
| `vision` | `8768` | `vision.jpeg.publish`、`vision.status`；`vision.publish` 仅用于兼容旧客户端 |

Envelope 约束：

- `protocol` 固定为 `astrbotex-zmq`，`version` 固定为 `1`。
- 请求和事件包含 ID、通道、方法、时间戳和 JSON payload。
- 响应使用 `kind=response`，并以 `reply_to` 关联请求 ID。
- 音频和视觉消息可附加一个二进制 multipart frame。
- 每条启用的 AstrBotEX ZeroMQ 客户端通道在启动时立即发送 `system.hello`，之后每 5 秒独立握手一次。A.E.B 收到握手后刷新该通道的在线时间。连续 30 秒没有收到匹配的成功应答时，EX 将该通道标记为未就绪，记录一次 `ERROR`（`AEB_HANDSHAKE_TIMEOUT`），并继续握手。恢复后自动就绪并记录一次 `INFO`（`AEB_HANDSHAKE_RECOVERED`）。
- AstrEX 连接管理器的协议上限为 64 MiB；A.E.B 文档给出的通道默认上限为文字 8 MiB、音频 25 MiB、视觉 64 MiB，部署时以双方较小限制为准。

YOLO 等视觉转发插件应把结构化 JSON 字段通过 `8766` 的 `vision.json.publish` 发送，不附加二进制帧；JPEG 原始字节通过 `8768` 的 `vision.jpeg.publish` 单独发送。A.E.B 默认分别保留最近 8 条 JSON 和 8 张 JPEG，并向 Bot 注册 `get_astrbotex_vision_json_buffer` 与 `get_astrbotex_vision_jpeg_buffer` 两个按需读取工具。JPEG 通道的元数据只用于帧关联，不应重复携带检测对象字段。

`ASTRBOT_BASE_URL` 仍表示 HTTP 兼容地址，而 `8766` 在当前 A.E.B 设计中又是 ZeroMQ 文字端口。部署前必须确认实际启用的是 ZeroMQ DEALER 连接还是兼容 HTTP 服务，不能仅凭端口号推断协议。

### 8b. 实例快照（备份与恢复）

`astrbot_ex/core/backup.py` 提供实例级快照的导出与导入，由 `SnapshotService` 统一入口，`build_server()` 装配为 `server.snapshot_service`。

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/api/v1/ex/backups` | 创建快照，返回文件名、大小、创建时间、文件数与 `download_url` |
| `GET` | `/api/v1/ex/backups/{filename}` | 下载指定快照 ZIP（`application/zip`，`Cache-Control: no-store`） |
| `POST` | `/api/v1/ex/backups/upload` | `multipart/form-data` 上传 ZIP 并恢复 |

快照范围与格式：

- 快照根为 `SNAPSHOT_ROOTS = ("profiles", "plugins")`，相对数据根目录解析（受 `ASTRBOTEX_DATA_DIR` 影响，见第 9 节）。源码、`.git`、`.agents`、`__pycache__`、`backups` 目录以及 `.log` / `.pyc` / `.pyo` / `.tmp` 文件被排除。**快照是运行态与插件部署的备份，不是代码备份。**
- 格式标识 `astrbotex-instance-snapshot`，`format_version = 1`，ZIP 内必须含 `manifest.json`。
- 版本兼容按 `major.minor` 家族判定：跨家族的快照被拒绝恢复，补丁号差异允许。
- 落盘位置为数据根下的 `backups/`；文件名形如 `astrbotex_snapshot_YYYYmmdd_HHMMSS_*.zip`。

导入侧的防护（全部抛 `SnapshotError`，HTTP 层转 400）：

- 上传上限 256 MiB；单文件上限 128 MiB；解压总量上限 1 GiB；文件数上限 10000；压缩比上限 200:1；`manifest.json` 上限 2 MiB。这些是 ZIP 炸弹与资源耗尽防护，不要为了"支持更大快照"直接放大。
- 逐条校验 ZIP 表项路径必须落在快照根内，拒绝绝对路径、`..` 穿越、符号链接与空字节。
- 下载接口的文件名校验独立存在（必须是纯文件名、`.zip` 结尾、不含 `/` `\` `..` 与空字节），路径穿越在这里也拦一道。

恢复流程是**先暂存、再替换、失败回滚**：解压到 `backups/.staging-<uuid>/` 校验通过后才替换目标目录，并通过 `before_replace` / `after_replace` / `after_rollback` 回调让调用方停机与重载。`SnapshotService` 内有 `RLock`，创建与恢复互斥。

改这里要同时检查 `tests/test_backup.py`，以及 Dashboard 的备份面板调用方。

## 决策 v2

### 当前 Goal、HostTask 与候选目录

`HostTask` 是 Host/A.E.B 的多步骤计划；EX 只持有一个 `currentGoal` 和至多一个待替代 Goal。当前步骤的动作及参数由 Host 绑定，Jev/Laya 只从 EX 本轮候选中选择，不生成参数或下一步骤。

`LocalPluginManager.refresh_capabilities()` 捕获实际已加载的 v2 manifest/config、插件 generation/state，并比较当前目录的 manifest/version/config；目录缺失或变化标记 unavailable，不把磁盘更新假装成已加载实例。guide 限 UTF-8 纯文本、8192 B，保留 hash/status/reason；disabled、非 ready、目录变化或 guide unavailable/rejected 均不能进入可执行目录。Catalog 深复制、语义变化才增 revision；legacy 插件不因此获得 v2 动作资格。

### Host 工具与公开回复边界

同一普通聊天 LLM 自行选择直接回复、澄清或 `manage_astrbotex_task`，不新增 router 模型、admin-only 或逐任务审批。工具只放入当前请求的 ToolSet，decision 模式移除旧 proposal tool；private planning/反馈不重复注入。工具只接受 create/update 的业务文本或 cancel/review 操作，不接受模型自报 task/user/session/robot/route 或物理命令。Host 从可信 event、已绑定 peer/route、EX session 和最新 capabilities 构造上下文，调用时重新校验。

create 要求 EX decision/execute、runtime running、合法生产 gate、可用动作和规划 provider；本人已有任务的 update/cancel/review 不要求 execution-ready 或规划 provider。控制仍须当前 peer/身份、唯一 owned task 与相应 session 校验；只有显式 review 可经既有停止证明流程核对旧 EX 会话，disabled 不等于可以绕过归属或停止证明。

`TaskStore` 在异步网络/规划前写入受理或操作 claim，重复 trusted Host message 只能取原回执；崩溃后的 unresolved claim 不成为重试许可。`claim_host_reply` 在公开结果发送前持久化，普通 buffered Host 的重复逻辑结果被丢弃，闲聊不受压制，受理本身不生成“已完成”或占位回复。去重依据可信消息身份而非 tool-call/network ID。

受支持的正常消息路径在 Host 选择 streaming 前使用公开消息 hook 缓冲，在公开 result decoration hook 消费回复回执。已有持久化 public claim 时，`_suppress_host_reply_replay()` 在公开消息 hook（并在请求 hook 复核）按可信身份停止重复 event，早于默认 agent 与工具状态输出；已加载 TaskStore 后不依赖 capabilities/provider 在线，重启也不重新授权。原首个待发送结果、无受理回执的闲聊及 private planning/反馈不被该规则压制。

它提供一个逻辑结果的 at-most-once，而非保证送达或每个物理 packet 恰好一次；Host 分段/TTS 可能形成多个包。第三方强制 live/streaming、主动 `send_by_session`、直接 `event.send`、并发 public claim 前的工具状态输出及其他绕过公开 hook 的路径不构成通用去重保证。

源入口：A.E.B 的 `main.py`（`ManageAstrBotEXTaskTool`、`prepare_host_task_output`、`guard_host_task_reply`）、`host_tasks.py`、`task_store.py`；具名回归为 `test_chat_tasks.py`、`test_task_admission.py`、`test_host_chat_routing.py`、`test_host_foundation.py`、`test_decision_replan.py`。

### Provider 配置、probe 与平台边界

`DecisionConfigStore` 持久化 `{schema_version:2,revision,config}`，saved 与 effective 分离；严格字段校验和 session/revision CAS，不从保存动作启动服务或执行 Goal。

- Jev 的 `service_connection` 固定 `model=jev-1.13.0`、`auth_mode=bearer`，默认 `https://api.typesafe.ai`；未核对 alias 拒绝。
- Laya 固定 `typed-decisions`；默认 external/deployment=null，不检查本地 Python/cache/CUDA，也不认领或结束外部服务。owned 仅可信 subprocess 部署与 `http://127.0.0.1:<配置端口>`，使用当前 Popen/generation guard，不能凭旧 PID、端口或进程名认领。
- URL path 前缀追加供应商路径；拒绝嵌入凭据、query/fragment 和重定向；HTTPS 使用正常 TLS 验证，明文 HTTP 仅 loopback。Jev 与 Laya secret 引用各自独立，不混用管理账号密码。
- key `keep` 不写文件/增版本，`set/clear` 发布新 CAS；空 set 或 keep/clear 携 value 拒绝。配置原子存储采用同目录暂存、文件 fsync、发布与恢复 fence；POSIX 另做目录 fsync。不确定发布保留 marker 并拒绝后续写入/后端映射，清理失败可能发生在 CAS 已提交后，不能盲重试旧 revision。
- Windows 已有可选 fchmod/正确 fd 关闭及 `.exe` owned preflight，不再笼统称 provider 不支持 Windows；POSIX mode 不证明 Windows ACL，Windows 文件发布也不提供 POSIX 目录 fsync 的同等保证。父句柄退出不证明整个子孙进程树或 GPU 工作停止。

生产执行须配置 gate 与内置 live transport 同时允许；注入 transport 默认不可执行，可信 fixture 的 `allow_test_execution` 不可经 HTTP/config 开启。Jev/Laya `probe()` 使用固定 wait-only 合成快照和生产 decoder，不提交业务 Goal、Action、Actor 或 Ledger；Laya `health_probe()` 与最小真实推理分开。probe 不保存配置、推进 CAS、启用执行或解除 `restart_required`。连接测试只证明供应商协议，不证明模型质量或机器人任务成功。

### 低置信拒绝、真实停止与 Goal 退役

`DecisionService._apply()` 在 execute 下先验证原响应与快照；任一 choice 低于后端 `min_confidence` 时以 `low_confidence` 拒绝整轮，选择 `request_replan` 时以 `backend_requested_replan` 拒绝整轮，均不进入新 Action dispatch。choice/score 原值进入有界 `decision_rejection`，不改成 wait、不默认第一项；达到阈值的正常 wait 保持当前 Goal，shadow 只记录选择。

拒绝先撤销授权、关闭 gate；已有动作须取得实际 Actor/Ledger `StopEvidence` 并复核当前 Dispatcher epoch、资源释放和终态。Controller/FeedbackJournal 在安全锁外收集前序账本事实、持久化 completion draft，然后在当前 Goal/revision/epoch 的 CAS 成功后退役并发布唯一 failed 事实。draft 不是已发布完成事实，重启不能自动提升为事实；存储或发布失败关闭执行，缺停止证明、unknown/timed_out 或迟到旧证据不得产生重规划许可或任务成功。

停止回执必须匹配 `operation_id + state=proven`；HTTP 返回、本地 cancel/close、健康或新客户端不等于证明。模型 `restart_required` 与 Actor 停止证据独立，owned/external 恢复边界见 [B07](docs/B07-LAYA-BACKEND.md)。退役反馈交回 Host 后只允许重规划未完成后缀，完成前缀不可重放；取消不自动规划，unknown/timed_out 转 resume_review。源入口为 `service.py`、`controller.py`、`feedback_journal.py`，回归为 `tests/test_decision_replanning.py`（EX 单元）及 [AstrBotVLA-tests](https://github.com/Steven-Wang-120/AstrBotVLA-tests/blob/main/docs/PR-REMEDIATION-20261007.md) 的 `validation_tests/integration/test_decision_aeb_replanning.py`（六项跨仓集成，原用例 ID 映射保留）。

### 管理激活与完整停止

`DecisionManagement._mode()` 的 execute 是真实激活操作：应用所选配置，owned 才启动/复用受守护的自有代次，经 RuntimeController 切 decision control mode、启动 runtime，再开启 decision execute。running 要同时满足这些状态与 production backend gate；无 Goal 时 Dispatcher 动作 gate 仍可关闭，不能把零工作误判为后端不可执行。Start 不提交 Goal、不自动再做外部供应商推理；失败撤授权并保留 failed/uncertain，不回退 legacy。

Stop 先撤销新执行、等待匹配框架停止证明，再停 runtime，并核对 registry 的 stop_error/state/runtime_started/runtime_starting/stop_proven 及 plugin_fault/fault 事件。仅 runtime IDLE 不够证明组件已停；证明失败显示 uncertain、拒绝重启，必须后续真实 Stop 成功。只有可证明归属的 owned 句柄才被结束，外部服务不被认领或 kill；runtime 关闭失败也继续尝试结束自有模型进程。框架组件关闭证据不是硬件物理停车证据。

激活/清理按 apply→service 顺序串行化，旧操作的清理不能结束已由新操作接管的 generation；恢复启动释放 service 锁后再取 apply→service，避免反向锁顺序。owned manager 捕获当前 key 引用和值；只有原代次确认退出、请求空闲且无 quarantine/ownership_unknown 才能换 manager/凭据，新 key 不清隔离。具体字段和验证入口见 [管理说明](docs/B08-DECISION-MANAGEMENT.md)。

## 内部实现

### 9. 服务装配

`astrbot_ex.core.api_server.build_server()` 是 composition root。它按顺序装配：

1. `EventBus` 与 `TopicBus`。
2. 感知配置、`SceneFusion` 和 `PerceptionCore`。
3. `PluginRegistry` 与 `AstrBotEXRuntime`。
4. `ConnectionManager` 和业务消息处理器。
5. 可选 AstrBot STT/TTS provider 代理与 `InteractionCore`。
6. `RuntimeController`、`VisionSourceManager` 和 `LocalPluginManager`。
7. 已发现且被配置为启用的本地插件。
8. `AstrBotBridge`、HTTP handler、SSE 与 Dashboard 静态服务。

未设置 `ASTRBOTEX_DATA_DIR` 时，数据根目录为项目根目录；设置后，默认 profile 和运行持久化文件从指定目录解析。

### 10. 运行循环与故障处理

`AstrBotEXRuntime.tick()` 仅在 `RUNNING` 状态推进。主要顺序为：

```text
插件 on_tick（合并重复 tick）
 -> 读取 motion bridge 的机器人状态
 -> PerceptionCore 获取视觉和扫描
 -> SceneFusion / WorldBuilder 更新世界状态
 -> 规则基于世界状态评估
 -> 策略选择 Goal
 -> 创建或推进 Skill
 -> SafetyGuard 校验并限幅 MotionIntent
 -> 规则再次基于意图评估
 -> motion bridge 发送动作
 -> InteractionCore.tick()
```

关键行为：

- 视觉或扫描 provider 缺失时，感知层返回空或过期元数据，不阻止 API 服务启动。
- motion bridge 不存在时，运动输出只记录事件，不会假定指令已执行。
- tick 中未处理的异常会使运行时进入 `FAULT`，停止当前技能，并尝试下发停止动作。
- `SafetyGuard` 核心默认限值为 `vx=0.35 m/s`、`vy=0.35 m/s`、`wz=1.2 rad/s`，另有 `max_duration_ms=1000`；急停状态强制三个分量为零。
- `SafetyGuard.filter_intent()` 的四道处理，按顺序：急停时返回空 `MotionIntent` 并标记 `blocked by estop`；`vx`/`vy`/`wz` 中出现非有限值（`NaN` / `±inf`）时整条意图作废，返回空 `MotionIntent` 并标记 `blocked by non-finite motion`；三个速度分量各自对称限幅到 `[-limit, limit]`；`duration_ms` 钳到 `[1, max_duration_ms]`，非数值类型回落为 `1`，`+inf` 取 `max_duration_ms`、`-inf` 取 `1`。
- 非有限值走的是**拦截**而不是限幅：单个分量为 `NaN` 会导致整条 `MotionIntent` 归零，不是只把该分量置零。
- 核心限幅不是底层硬件保护的替代品，底层控制器仍需独立执行最终安全约束。

### 11. 感知与世界构建

`PerceptionCore` 从当前视觉 provider 获取检测结果，并在存在 scan/telemetry provider 时获取扫描数据。`SceneFusion` 将目标水平像素位置换算为雷达方位角，再在角度容差和时间窗口内选择距离样本；`WorldBuilder` 将融合结果写入当前世界状态。

当前实现以同步 provider 读取为主。异步感知主题、稳定 track ID、风险等级、按需最近帧以及 VLM 快照/embedding 工具属于后续演进项，不能作为已完成接口依赖。

### 12. Bridge 上下文生命周期

`AstrBotBridge` 的上下文默认有效期为 15 秒，普通 observation block 默认 TTL 为 1000 ms。来自 TopicBus 的消息如果自带 `ttl_ms`，优先使用消息 TTL。

上下文构建时组合运行状态、世界状态、事件、感知结果和插件主题块，并快照本次允许的 affordance。提案处理不重新解释自然语言，只对快照中的动作和结构化参数进行校验。这样可以避免 LLM 在上下文生成后使用新增、已撤销或数据已过期的动作。

### 13. 插件生命周期与并发

`LocalPluginManager` 负责发现、校验、安装、配置、加载和卸载插件。`PluginRegistry` 保存运行时能力插槽，`PluginActor` 为每个插件提供隔离执行环境。

- 每个插件由一个受管理工作线程串行执行方法。
- 默认单次 actor 调用超时为 2 秒。
- 高频 `on_tick` 可被合并，避免慢插件导致邮箱无限堆积。
- 插件停止时必须能够在有限时间内退出；设备 I/O 不应使用无限阻塞。
- manifest 的 capability 决定插件被映射到视觉、遥测/扫描、运动、麦克风、扬声器、规则、策略、技能或追踪等插槽。
- manifest、profile 中的启用状态及运行依赖必须同时满足，插件才会真正可用。

### 14. TopicBus 语义

`TopicBus` 是进程内消息总线，不是跨进程传输协议。`TopicMessage` 字段包括：

- `topic`：主题名，插件主题通常使用 `plugin_id.message_name`。
- `timestamp`：消息时间。
- `source`：发布者。
- `payload`：结构化内容。
- `frame`：可选二进制帧。
- `seq`：主题内序号。
- `ttl_ms`：可选有效期。

连续状态应通过 `get_latest()` 消费；必须逐条处理的命令或事件应通过 `subscribe_inbox()` 或 `PluginContext.subscribe()` 使用有界 inbox。最近历史默认每个主题保留 50 条；inbox 满时丢弃最旧消息，以限制内存并保护发布者。

核心交互主题包括：

- `interaction_core.message.incoming`
- `interaction_core.message.outgoing`
- `interaction_core.message.backchannel`
- `interaction_core.message.confirmation`
- `interaction_core.audio.capture`
- `interaction_core.audio.play`
- `interaction_core.audio.stop`

### 15. 交互链路

`InteractionCore` 使用独立工作队列处理可能耗时的文本、STT 和 TTS 操作，避免阻塞 runtime tick。典型音频链路为：

```text
mic_input 插件原始音频
 -> STT provider
 -> AstrBot text interaction
 -> interaction.reply
 -> TTS provider
 -> interaction_core.audio.play
 -> speaker_output 插件
```

麦克风也可直接发布已识别文本。播放期间，核心通过捕获暂停/恢复和回声过滤减少扬声器内容重新进入识别链路；`interaction_core.audio.stop` 用于中止当前播放。

### 16. ConnectionManager

`ConnectionManager` 管理连接配置、适配器生命周期、请求关联、超时、协议校验和业务通道选择。当前适配器覆盖 ZeroMQ 与 WebSocket 类型。

对 `text`、`audio`、`vision` 的业务调用使用 `request_feature()`：管理器只选择已启用、已启动且 feature 匹配的连接。请求在等待窗口内未收到对应 `reply_to` 时抛出超时错误；协议名、版本或通道不匹配的消息会被拒绝。

## 配置参数详解

### 17. 命令行参数

服务入口支持：

| 参数 | 环境变量回退 | 默认值 | 说明 |
|---|---|---:|---|
| `--host` | `ASTRBOTEX_HOST` | `127.0.0.1` | HTTP 监听地址 |
| `--port` | `ASTRBOTEX_PORT` | `8765` | HTTP 与 Dashboard 端口 |
| `--tick-hz` | `ASTRBOTEX_TICK_HZ` | `20` | 运行循环目标频率 |

命令行值优先于环境变量。

### 18. AstrEX 环境变量

| 参数 | 源码默认值 | 作用与注意事项 |
|---|---|---|
| `ASTRBOTEX_HOST` | `127.0.0.1` | HTTP 监听地址；容器通常显式设为 `0.0.0.0` |
| `ASTRBOTEX_PORT` | `8765` | HTTP/Dashboard 端口 |
| `ASTRBOTEX_TICK_HZ` | `20` | runtime tick 频率；提高前需确认插件与设备 I/O 可承受 |
| `ASTRBOTEX_DATA_DIR` | 项目根目录 | profile、视觉源、插件状态和连接持久化根目录 |
| `ASTRBOT_BASE_URL` | `http://127.0.0.1:8766` | AstrBot HTTP 兼容服务基址；不要与 ZMQ 文字通道混淆 |
| `ASTRBOTEX_SESSION_ID` | `astrbotex_default` | 交互请求使用的 AstrBot 会话标识 |
| `ASTRBOTEX_TIMEOUT_SEC` | `5` | 普通 AstrBot/STT 请求超时；`.env.example` 示例为 `10` |
| `ASTRBOTEX_TTS_TIMEOUT_SEC` | `30` | TTS 合成超时 |
| `ASTRBOTEX_STT_ENABLED` | 空/关闭 | `true` 或 `1` 时创建 STT provider 代理 |
| `ASTRBOTEX_TTS_ENABLED` | 空/关闭 | `true` 或 `1` 时创建 TTS provider 代理 |

`.env.example` 还包含容器镜像、容器名、AstrBot Web/平台端口、MQTT 和 NapCat 等 compose 变量。这些变量由容器编排消费，不一定由 AstrEX Python 进程直接读取。

### 19. `perception.json`

默认路径：`profiles/default/perception.json`。

#### `camera`

| 参数 | 默认值 | 说明 |
|---|---:|---|
| `hfov_deg` | `90.0` | 相机水平视场角，单位为度 |
| `image_width_px` | `640` | 用于目标横坐标换算的图像宽度 |
| `image_height_px` | `480` | 图像高度 |
| `to_lidar_yaw_offset_deg` | `0.0` | 相机坐标到雷达坐标的偏航补偿 |
| `x_to_lidar_angle_sign` | `-1.0` | 图像横坐标到雷达角度的方向符号 |

#### `fusion`

| 参数 | 默认值 | 说明 |
|---|---:|---|
| `bearing_tolerance_deg` | `8.0` | 视觉方位与雷达数据允许的角度偏差 |
| `time_window_ms` | `150` | 视觉与雷达观测允许的时间差 |
| `range_min_m` | `0.05` | 可接受的最小距离 |
| `range_max_m` | `12.0` | 可接受的最大距离 |
| `range_window_deg` | `3.0` | 目标方位附近的雷达采样窗口 |
| `range_select_method` | `min` | 窗口内距离选择方式；当前默认取最小值 |

标定参数错误会直接影响目标归属和距离判断。修改后应使用已知方位、已知距离的目标重新验证，不能只检查 JSON 是否可解析。

### 20. `vision_sources.json`

默认路径：`profiles/default/vision_sources.json`。

顶层字段：

- `active_source`：当前使用的视觉源 ID。
- `sources`：视觉源配置数组。

每个 source 支持：

| 参数 | 说明 |
|---|---|
| `id` | 唯一源标识，供活动源和 API 引用 |
| `type` | 当前常用 `mock` 或 `local_api` |
| `enabled` | 是否允许使用该源 |
| `result_endpoint` | 拉取结构化识别结果的地址 |
| `preview_url` | Dashboard 预览地址 |
| `snapshot_url` | 静态快照地址 |
| `timeout_ms` | 单次结果请求超时 |
| `stale_after_ms` | 结果超过该时长后视为过期 |
| `min_confidence` | 目标最低置信度 |
| `metadata` | 源特有扩展信息 |

仓库当前活动源为开发用 `mock_http_vision`，地址指向本机 `8770` 端口。真实部署必须替换或切换到实际视觉服务，并根据网络延迟调整超时与过期阈值。

### 21. `plugins_state.json`

默认路径：`profiles/default/plugins_state.json`。`enabled_plugins` 使用插件 ID 到布尔值的映射，控制发现后的默认加载状态。当前 profile 中标记为启用的四个插件：

- `rescue_topic_can_controller_plugin`
- `demo_trace_plugin`
- `lidar_pose_plugin`
- `astrbotex_ros2_vision_plugin`

这四项是旧插件遗留的启用标记，对应插件目录已不在仓库内，因此不会被发现。仓库当前实际内置的只有 `plugins/vision/astrbotex_embedded_yolo_vision_plugin` 和 `examples/ros2_echo`，两者默认禁用。

启用标记不保证插件可运行。插件目录、manifest、Python 依赖、系统库、设备权限和外部服务必须同时满足。插件的详细业务参数及 pub/sub 开关也会持久化在该 profile 状态中。

### 22. `connections.json`

默认位置为数据目录下的 `profiles/default/connections.json`。仓库可能不预置此文件；连接通过 API/Dashboard 创建后由运行时持久化。

AstrEX 协议连接至少需要正确指定：

- 连接类型及端点地址。
- `protocol_profile=astrbotex`。
- `channel` 为 `text`、`audio` 或 `vision`。
- 是否启用及是否随服务启动。
- 与 A.E.B 一致的协议版本、通道端口和超时策略。

每种业务 feature 应只有一个明确的活动连接，避免请求被路由到非预期 peer。

### 23. 任务 profile

`astrbot_ex/profiles/rescue_ball_2025/mission.json` 当前定义：

- 任务 ID：`rescue_ball_2025`。
- tick 频率：`20`。
- 目标：将 `rescue_target` 移动至 `home_safe_zone`。
- 单次最多处理 3 个实体，其中危险实体最多 1 个。
- 首个实体语义为 `own_normal`。

任务 profile 属于运行行为的一部分。修改目标、限制或频率时，应视为代码级行为变更并执行对应场景测试。

## 维护与验证

- HTTP 路径变更：同步检查 `astrbot_ex/core/api_server.py`、Dashboard 调用方和 `tests/test_api_server.py`。
- Topic 或 manifest 变更：检查所有发布者、消费者、`LocalPluginManager`、插件状态 profile 和相关插件测试。
- proposal/action 变更：检查上下文 TTL、动作 owner、参数 schema、必需 block、新鲜度和运行状态限制。
- ZeroMQ envelope 或 method 变更：同时检查 AstrEX `ConnectionManager` 与 A.E.B 的 `zmq_transport.py`/README。
- 环境变量和 profile 变更：同步检查 `.env.example`、`compose.yml`、默认 profile 和部署数据目录。
- 快照格式或限值变更：同步检查 `SNAPSHOT_ROOTS`、`SnapshotLimits`、`manifest.json` 字段、版本家族校验、`tests/test_backup.py` 和 Dashboard 备份面板；放宽任何限值前先确认 ZIP 炸弹防护仍然成立。
- 本文记录当前已实现行为；异步视觉上下文、稳定追踪和更多 VLM 帧处理能力应在实现与测试落地后再加入正式接口章节。
