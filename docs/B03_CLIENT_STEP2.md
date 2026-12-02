# B03 第二步：C 组（真实授权发行/验证 + 组合层接线）

本文只说明 C 组负责的四个产品文件与该组端到端测试；共享类型与端口策略属 A 组，
`environments/plugin_api.py` 的发送守卫接入属 B 组。

## 1. 新增：`astrbot_ex/core/actions/authorization.py`

`ParentAuthorizationService` 同时实现 `AuthorizationVerifier` 与 `SendGuard`，
由组合层为所有真实 action owner 共享一个实例。

**发行 `issue(binding, *, facade, parent_command_id, port_id)`**（插件线程）：

1. `binding` 必须等于 `dispatcher._owners[binding.owner].binding`（短持 `dispatcher._lock`）。
2. `facade` 必须是组合层登记过的那个 `PluginRosFacade`（`register_owner` 注入）；端口事实
   （端点、接口、环境代次、重绑代次、`controlled` 策略）全部从**真实 port 对象**短持
   `port.lock` 读出后立即释放，不接受调用方提供。端口策略必须与注册 manifest 一致
   （`_policy_scope` 做顺序无关比较），否则 `controlled_port_unauthorized`。
3. `action_id` **只取自 `live.command.action_id`**，必须在该端口的 `controlled.actions` 里，
   其 resources 非空且 ⊆ `owner.manifest.by_id(action_id).resources`，否则
   `controlled_action_undeclared`。
4. `ledger.get(parent).result(ledger_timeout)` 在**锁外**有界等待：`None` 或状态不在
   `{admitted, accepted, running}` → `authorization_parent_not_live`；`owner/generation` 不符 →
   `authorization_scope_mismatch`；`held_resources` 非空且 ⊇ 声明资源，否则
   `authorization_resource_mismatch`。资源取自账本 `held_resources`，不取自请求。
5. 再短持 `dispatcher._lock`：重新核对 `_live[parent]` 是同一对象、owner 同一、非终态、未
   `stop_requested`/`send_revoked`、`context is _context`、`gate_epoch == _epoch`、
   `_versions`/`_runtime_state` 一致；`live.context.ex_session` 与 `canonical_command` 中
   `command.ex_session` 比对（**canonical 里没有 task_id，`task_id` 只取 `live.context.task_id`**）。
6. `expires = min(context.expires_ns, live.deadline_ns, now + ttl_ms*1e6)`。
7. `ParentAuthorization.session_id` 取 `self.session_id()`（= `session_provider()` 的当前值，
   即 **environment session**），**不是** `live.context.ex_session`（后者是业务会话，只用于比对）。
8. 铸造后登记 `_Issued`：保存**原对象身份** + **独立复制的全部字段 tuple** + `live`/`context`
   引用 + `gate_epoch` + `issued_ns`。

**`_check_locked` 是 `verify` 与 `execute_send` 的共用检查**（调用方持有
`dispatcher._lock`、session 已在其外读取）：

- 发行记录必须存在、`record.authorization is authorization`、字段 tuple 与登记副本逐一相等
  （`dataclasses.replace` 复制、`object.__setattr__` 篡改、私有工厂新铸、旧 ID 复活都在此被拒）；
- `dispatcher._live[parent] is record.live`、`record.context is dispatcher._context`、
  `record.gate_epoch == dispatcher._epoch`；
- **当前父状态**：非终态、未 `stop_requested`、未 `send_revoked`；
- 逐字段比对 port/facade/端点/接口/两代次/owner/generation/session；
- **TTL**：授权 `expires_monotonic_ns`、父 `deadline_ns`、`context.expires_ns` 是否仍大于 now；
- 最后调 `dispatcher.parent_send_permit(...)`（与 `_execution_guard` 同源，含必需观测新鲜度）。

`verify` 把这些映射成 `VerificationDecision`，异常一律转成 `(False, ...)`，**绝不抛**。

`execute_send(facts, send)` 在**同一个** `dispatcher._lock` 临界区内调用 `_check_locked`，
再核段记录 `deadline_monotonic_ns`/`deadline_session_id`，全通过才调 `send()`；拒绝抛
`SendPermitRejected`，`send()` 自身异常原样透传。`now` 由 service 用 `clock_ns()` 自取，
不信任调用方时间。

**锁序**：`issue` 的账本等待在锁外且有界；`execute_send` 不读数据库、不取 port/manager 锁，
session 只读内存缓存（见 §3），因此唯一新增边是 `port.lock -> dispatcher._lock`。
`_execution_guard` 语义与账本事务未改。

## 2. `astrbot_ex/core/actions/dispatcher.py`

- `_Live` 增 `send_revoked: bool = False`。
- 新增 `_observations_fresh(live, owner, now)`，`_execution_guard` 与 `parent_send_permit`
  共用，避免两套复制逻辑漂移（Codex 第一轮指出的缺失）。
- 新增 `parent_send_permit(command_id, binding) -> bool`（持 `_lock`）：条件同
  `_execution_guard`，但**不要求 `delivered`**，并额外要求 `not live.send_revoked`。
- **同步失效点**：`_persist` 第一个 `with self._lock:` 块内，`status` 为终态或 `unknown` 时
  置 `live.send_revoked = True`——先于任何 `ledger.report(...).result()`，因此资源释放之前
  新发送资格已撤销。

## 3. `astrbot_ex/core/local_plugins.py`

- `action_dispatcher is not None` 时构造共享 `ParentAuthorizationService`，
  `session_provider=self._contract_session`。
- **session 只读内存**：`_session_cache` 由环境事件（`environment`/`environment_changed`/
  `fault`）回调刷新，`_contract_session()` 直接返回缓存值。**不调用
  `EnvironmentManager.snapshot()`**——`EnvironmentManager.select` 在 `environment._lock` 内调
  `action_service.revoke()`（取 `dispatcher._lock`），而守卫路径持有 `dispatcher._lock`；
  若守卫再读 `snapshot()` 就是真实的锁反转，且会阻塞 native lane（Codex 第一轮第 3 项）。
- `_contract_seams()`：session 非空 → `CommandContractSeams(session_id=s, verifier=svc,
  segment_store=None, send_guard=svc)`；为空 → 全空 `CommandContractSeams()`（拒绝）。
  **产品组合层永不给 `segment_store` 赋非 None**。
- `_create_plugin` 的 `PluginRosFacade(...)` 追加 `command_contract=self._contract_seams()`。
- `_before_action_load` 在 `actions._bind(...)` 后：先 `service.register_owner(binding, record.ros)`
  登记可信 facade，再 `actions._bind_authorizer(binding, lambda parent, port: service.issue(...))`。
  异常回滚沿用现有 `except`：`_revoke()` + `unregister_owner` + `dispatcher.remove_owner`。
- 撤销复用 `_remove_action_owner`（`_revoke` 清空 authorizer + `unregister_owner` +
  `dispatcher.remove_owner`）；**不在** `facade.close()` 里撤销。
- `action_dispatcher is None` 时行为完全不变（`_authorization` 为 None，seams 为空）。

## 4. `tests/test_b02_controlled_compose.py`

真实组合层：真 `ActionLedger`（临时 SQLite）+ 真 `ActionDispatcher` + 真 `ActionService` +
真 `PluginRegistry`/`PluginActor` + 真 `LocalPluginManager` + 真 `EnvironmentManager` +
真 `PluginRosFacade` + 假 ActionServer（`CommandAdapter`/`NativeAction`，来自
`tests/test_ros2_command_clients.py`）。唯一替身是**仅测试使用**的内存段库，且只在
`enable_test_segment_store()` 内注入；产品 seams 保持 `segment_store=None`（有专门用例断言
正式入口仍返回 `segment_store_unwired`）。

覆盖：有效 admission 与资源占用后才可取授权；无父命令/未 admission/终态/错误 owner·代次·端口·
资源·端点·接口·重绑代次/session → 0 次原生 goal；篡改、直接构造、私有工厂新铸、
`dataclasses.replace` 复制、A 端口授权给 B、另一 facade → 0 次；合法授权 + 假段库 + 假
ActionServer → 恰好一次且 UUID == `derive_goal_id`；入队后 cancel / gate / version / 资源释放 /
owner 卸载 / 段 deadline / 父 lease 过期 / 会话轮换 → flush 后 0 次且门禁重开不复活；重绑后
同端口同环境代次不得复用旧授权；父停止后禁止新运动但已发原 Goal 的取消路径仍追原 UUID。
`test_execute_send_does_not_wait_for_the_environment_snapshot_lock` 用另一线程持有
`environment._lock`，断言真实 `execute_send` 仍在 2 秒内完成（锁反转回归）。
