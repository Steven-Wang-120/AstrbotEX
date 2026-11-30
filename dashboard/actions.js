window.ActionsPage = (() => {
  const BASE = '/api/v1/ex/decision';
  const $ = id => document.getElementById(id);
  const selected = () => state.catalog?.actions.find(row => row.action_key === state.id);
  const hasDraft = () => {
    const row = selected();
    return Boolean(row && (state.reset || $('actionPrompt').value !== row.prompt));
  };
  const state = { active: false, request: null, catalog: null, id: '', reset: false };
  const errors = {
    action_prompt_revision_conflict: '提示词已在其他窗口更新。请刷新后核对。',
    revision_conflict: '决策配置已更新。请刷新后重试。',
    session_conflict: '服务已重启。请刷新后重试。',
    action_manifest_changed: '插件更新了该动作。请刷新后核对。',
    action_catalog_changed: '动作列表已变化。请刷新后重试。',
    action_unavailable: '所选动作暂不可用于试解析。',
    action_prompt_storage_unavailable: '提示词暂不可读取。',
    invalid_model_reply: '模型没有返回受支持的 JSON 结果。',
    invalid_model_json: '模型返回的 JSON 格式无效。',
    model_action_not_available: '模型选择了当前不可用的动作。',
    model_parameter_schema_invalid: '模型填写的参数不符合动作规则。',
    missing_or_invalid_secret: '请检查决策页保存的模型密钥。',
    http_401: '模型服务拒绝了当前密钥。',
    http_403: '模型服务拒绝访问。',
    http_404: '请检查模型服务地址和模型名称。',
    transport_failure: '无法连接模型服务，请检查决策页配置。',
    deadline_exceeded: '模型响应超时。',
  };
  function notice(id, value) { $(id).textContent = value; }
  function buttons() {
    const row = selected(), busy = Boolean(state.request);
    $('actionRefresh').disabled = busy || !managementCredential;
    $('actionSave').disabled = busy || !hasDraft();
    $('actionReset').disabled = busy || !row || (row.override_prompt === null && !hasDraft());
    $('actionPrompt').readOnly = busy;
    $('actionInstruction').readOnly = busy;
    $('actionPreview').disabled = busy || !state.catalog?.actions.some(action => action.available)
      || !$('actionInstruction').value.trim();
    for (const entry of $('actionList').children) entry.disabled = busy;
  }
  function showList() {
    const query = $('actionSearch').value.trim().toLowerCase();
    const rows = state.catalog?.actions.filter(row => [row.action_id, row.owner, row.description]
      .some(value => value.toLowerCase().includes(query))) || [];
    $('actionList').replaceChildren(...rows.map(row => {
      const button = document.createElement('button');
      const id = document.createElement('strong'), owner = document.createElement('small');
      button.type = 'button';
      button.className = 'action-entry';
      button.setAttribute('aria-pressed', String(row.action_key === state.id));
      id.textContent = row.action_id;
      owner.textContent = [row.owner, row.dispatch_only ? '旧版 Topic' : '', row.available ? '' : '暂不可用']
        .filter(Boolean).join(' · ');
      button.append(id, owner);
      button.addEventListener('click', () => {
        if (state.request || row.action_key === state.id || !discardAllowed()) return;
        state.id = row.action_key;
        clearPreview();
        showEditor();
        showList();
        $('actionList').querySelector('[aria-pressed="true"]')?.focus();
      });
      return button;
    }));
    notice('actionEmpty', rows.length || !state.catalog ? '' : state.catalog.actions.length ? '没有匹配的动作。' : '还没有插件注册动作。');
    buttons();
  }
  function showEditor() {
    const row = selected();
    state.reset = false;
    $('actionSelectHint').hidden = Boolean(row);
    $('actionEditor').hidden = !row;
    notice('actionName', row?.action_id || '');
    notice('actionDescription', row?.description || '');
    $('actionDispatchHint').hidden = !row?.dispatch_only;
    notice('actionPromptSource', { default: '动作提示词 · 插件默认', override: '动作提示词 · 已自定义',
      stale: '动作提示词 · 插件已更新，旧提示词未启用' }[row?.prompt_source] || '动作提示词');
    $('actionPrompt').value = row?.prompt || '';
    notice('actionSchema', row ? JSON.stringify(row.schema, null, 2) : '');
    buttons();
  }
  function clearPreview() {
    notice('actionPreviewMessage', '');
    notice('actionPreviewResult', '');
    $('actionPreviewResult').hidden = true;
  }
  function discardAllowed() { return !hasDraft() || window.confirm('放弃未保存的提示词修改？'); }
  function envelope() {
    return { ex_session: state.catalog.ex_session, expected_revision: state.catalog.revision };
  }
  async function request(path, signal, body) {
    const response = await managementFetch(BASE + path, { signal,
      ...(body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}) });
    const data = await response.json();
    if (!response.ok || data.ok === false) throw Object.assign(new Error(data.code), { code: data.code });
    return data;
  }
  async function run(statusId, work) {
    if (!state.active || state.request || !managementCredential) return;
    const controller = new AbortController();
    state.request = controller;
    const timer = setTimeout(() => controller.abort(), 30000);
    buttons();
    try {
      await work(controller.signal);
    } catch (error) {
      if (state.request === controller) notice(statusId, errors[error.code] ||
        (controller.signal.aborted ? '请求超时。请刷新后核对结果。' : '请求未完成，请检查连接后重试。'));
    } finally {
      clearTimeout(timer);
      if (state.request === controller) { state.request = null; buttons(); }
    }
  }
  function receiveCatalog(data) {
    state.catalog = data;
    if (!selected()) state.id = '';
    showEditor();
    showList();
  }
  function refresh() {
    return run('actionMessage', async signal => {
      notice('actionMessage', '正在读取动作…');
      const data = await request('/action-prompts', signal);
      signal.throwIfAborted();
      receiveCatalog(data);
      clearPreview();
      notice('actionMessage', '已读取 ' + data.actions.length + ' 个动作。');
    });
  }
  function save() {
    const row = selected();
    if (!row || !hasDraft()) return;
    return run('actionMessage', async signal => {
      notice('actionMessage', '正在保存提示词…');
      const data = await request('/action-prompts', signal, { ...envelope(), action_key: row.action_key,
        action_version: row.action_version, prompt_revision: state.catalog.prompt_revision,
        prompt: state.reset ? null : $('actionPrompt').value });
      signal.throwIfAborted();
      receiveCatalog(data);
      clearPreview();
      notice('actionMessage', '提示词已保存。');
    });
  }
  function preview() {
    const instruction = $('actionInstruction').value.trim();
    if (!instruction) return;
    return run('actionPreviewMessage', async signal => {
      clearPreview();
      notice('actionPreviewMessage', '正在解析…');
      const row = selected();
      const draft = hasDraft() ? { action_key: row.action_key, action_version: row.action_version,
        prompt: state.reset ? '' : $('actionPrompt').value } : null;
      const { operation_id } = await request('/action-preview', signal, { ...envelope(), instruction, draft });
      while (true) {
        signal.throwIfAborted();
        const { operation } = await request('/operations/' + encodeURIComponent(operation_id), signal);
        signal.throwIfAborted();
        if (operation.state === 'pending' || operation.state === 'running') {
          await new Promise(resolve => setTimeout(resolve, 300));
          continue;
        }
        if (operation.state !== 'succeeded') throw Object.assign(new Error(), { code: operation.error_code });
        const result = operation.result;
        if (result.state === 'ready') {
          notice('actionPreviewMessage', '解析出 ' + result.actions.length + ' 个动作，参数校验通过。' +
            (result.actions.some(action => action.dispatch_only) ? '末步发送后没有完成回执。' : ''));
          notice('actionPreviewResult', JSON.stringify(result.actions.map(({ action_id, params }) => ({ action_id, params })), null, 2));
          $('actionPreviewResult').hidden = false;
        } else {
          notice('actionPreviewMessage', ({
            no_available_actions: '当前没有可用动作。',
            legacy_action_requires_final_position: '旧版 Topic 动作没有完成回执，只能单独使用或放在最后。',
          })[result.reason] || '无法解析整句指令。请补齐参数或改用更明确的说法。');
        }
        return;
      }
    });
  }
  function clear() {
    state.request?.abort();
    state.request = state.catalog = null;
    state.id = '';
    $('actionInstruction').value = '';
    $('actionSearch').value = '';
    showList();
    showEditor();
    clearPreview();
  }
  function credentialChanged() {
    clear();
    notice('actionMessage', managementCredential ? '' : '请输入管理凭据后查看动作。');
    if (state.active) refresh();
  }
  function enter() {
    if (state.active) return;
    state.active = true;
    credentialChanged();
  }
  function leave() {
    if (!discardAllowed()) return false;
    state.active = false;
    clear();
    return true;
  }
  function init() {
    $('actionRefresh').addEventListener('click', () => { if (discardAllowed()) refresh(); });
    $('actionSearch').addEventListener('input', showList);
    $('actionPrompt').addEventListener('input', () => {
      state.reset = false;
      notice('actionMessage', hasDraft() ? '提示词有未保存的修改。' : '');
      clearPreview();
      buttons();
    });
    $('actionInstruction').addEventListener('input', () => { clearPreview(); buttons(); });
    $('actionSave').addEventListener('click', save);
    $('actionReset').addEventListener('click', () => {
      const row = selected();
      if (!row) return;
      $('actionPrompt').value = row.default_prompt;
      state.reset = row.override_prompt !== null;
      notice('actionMessage', hasDraft() ? '保存后恢复插件默认提示词。' : '');
      clearPreview();
      buttons();
    });
    $('actionPreview').addEventListener('click', preview);
    buttons();
  }
  return { init, enter, leave, hasDraft, credentialChanged };
})();
