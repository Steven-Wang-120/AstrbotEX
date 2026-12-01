(() => {
  const el = id => document.getElementById("ws" + id);
  const base = "/api/v1/ex/worldstate/";
  const post = (action, body) => apiJson(base + action, {method:"POST", body:JSON.stringify(body)});
  let config = {revision:0, views:[]}, catalog = {sources:[], consumers:[]}, draft;
  let fieldTicket = 0, reloadTicket = 0;
  const notice = message => { el("Notice").textContent = message; };
  const attempt = fn => async () => { try { await fn(); } catch (error) { notice(error.message); } };
  function checkbox(parent, label, value, checked, onChange) {
    const row = document.createElement("label"), input = document.createElement("input");
    input.type = "checkbox"; input.checked = checked; input.value = value;
    input.onchange = () => onChange(input.checked);
    row.append(input, document.createTextNode(" " + label));
    row.style.display = "block"; parent.append(row);
  }
  function selectView(view) {
    draft = view ? structuredClone(view) : {id:"v_" + Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2,"0")).join(""),
      name:"", consumers:[], sources:[]};
    el("Name").value = draft.name;
    el("Topic").textContent = "worldstate.views." + draft.id;
    el("Result").textContent = "";
    el("Delete").disabled = el("Preview").disabled = !view;
    const choices = new Set(["ex","astrbot", ...catalog.consumers.map(id => "plugin:" + id), ...draft.consumers]);
    el("Consumers").replaceChildren();
    for (const id of choices) checkbox(el("Consumers"), ({ex:"EX 决策模型",astrbot:"上层 AstrBot"})[id] || id,
      id, draft.consumers.includes(id), enabled => {
        draft.consumers = draft.consumers.filter(x => x !== id);
        if (enabled) draft.consumers.push(id);
      });
    const select = el("Source"); select.replaceChildren();
    const sources = new Map(catalog.sources.map(s => [s.key, s.label]));
    for (const s of draft.sources) if (!sources.has(s.key)) sources.set(s.key, s.key);
    for (const [key, label] of sources) select.add(new Option(label + " · " + key, key));
    if (draft.sources.length) select.value = draft.sources[0].key;
    showFields(); summary();
  }
  function selection(key) { return draft.sources.find(row => row.key === key); }
  function field(key, path, enabled) {
    let row = selection(key);
    if (!row && enabled) {
      row = {key, fields:[], ttl_ms:Number(el("TTL").value)}; draft.sources.push(row);
    }
    if (!row) return;
    row.fields = row.fields.filter(f => f !== path);
    if (enabled) row.fields.push(path);
    if (!row.fields.length) draft.sources = draft.sources.filter(s => s !== row);
    summary();
  }
  function summary() {
    el("Summary").textContent = draft.sources.map(s => s.key + " (" + s.fields.length + ")").join(" · ");
  }
  async function showFields() {
    const key = el("Source").value, ticket = ++fieldTicket;
    const meta = catalog.sources.find(s => s.key === key) || {};
    const selected = selection(key);
    el("TTL").value = selected?.ttl_ms || 1500;
    el("Fields").replaceChildren();
    const notes = [meta.message_type, meta.enabled === false ? "发布未启用" : "",
      ...(meta.publishers || []).map(p => p.qos ? JSON.stringify(p.qos) : "")].filter(Boolean);
    el("Diagnostics").textContent = notes.join(" · ");
    let available = meta.fields || [];
    if (key.startsWith("ros:")) {
      try { available = [...available, ...(await post("fields", {key})).fields]; }
      catch (error) { if (ticket === fieldTicket) el("Diagnostics").textContent = error.message; }
    }
    if (ticket !== fieldTicket) return;
    const groups = new Map();
    for (const path of Array.from(new Set([...available, ...(selected?.fields || [])])).sort()) {
      let parent = el("Fields");
      const parts = path.split(".");
      for (let i=1; i<parts.length; i++) {
        const prefix = parts.slice(0,i).join(".");
        if (!groups.has(prefix)) {
          const detail = document.createElement("details"), label = document.createElement("summary");
          label.textContent = parts[i-1]; detail.append(label); detail.open = true;
          parent.append(detail); groups.set(prefix, detail);
        }
        parent = groups.get(prefix);
      }
      checkbox(parent, parts.at(-1), path, selected?.fields.includes(path) || false, on => field(key,path,on));
    }
    if (!el("Fields").childElementCount) el("Fields").textContent = "等待来源提供字段，可先填写已知路径。";
  }
  function renderViews() {
    el("Views").replaceChildren();
    for (const view of config.views) {
      const button = document.createElement("button"); button.type = "button"; button.className = "btn btn-ghost";
      button.textContent = view.name; button.onclick = () => selectView(view); el("Views").append(button);
    }
    if (!config.views.length) el("Views").textContent = "尚无订阅";
  }
  async function reload(preferred) {
    const ticket = ++reloadTicket;
    const [next, outputs] = await Promise.all([apiJson(base+"views"), apiJson(base+"catalog")]);
    if (ticket !== reloadTicket) return;
    config = next; catalog = outputs; renderViews();
    selectView(config.views.find(v => v.id === preferred) || config.views[0]); notice("");
  }
  el("Source").onchange = showFields;
  el("TTL").oninput = () => { const s = selection(el("Source").value); if (s) s.ttl_ms = Number(el("TTL").value); };
  el("Add").onclick = () => {
    const path = el("Path").value.trim(), key = el("Source").value;
    if (!path || !key) return;
    field(key,path,true); el("Path").value = ""; showFields();
  };
  el("New").onclick = () => selectView(null);
  el("Refresh").onclick = attempt(() => reload(draft?.id));
  el("Save").onclick = attempt(async () => {
    draft.name = el("Name").value;
    const id = draft.id;
    await post("save",{revision:config.revision, view:draft});
    await reload(id); notice("订阅已保存");
  });
  el("Preview").onclick = attempt(async () => {
    const id = draft.id, data = await post("preview",{id});
    if (id === draft.id) el("Result").textContent = JSON.stringify(data,null,2);
  });
  el("Delete").onclick = attempt(async () => {
    if (!window.confirm("删除订阅“" + draft.name + "”？")) return;
    await post("delete",{revision:config.revision,id:draft.id}); await reload();
  });
  window.WorldstatePage = {enter:attempt(() => reload(draft?.id))};
})();
