(() => {
  const el = id => document.getElementById("ws" + id);
  const url = name => "/api/v1/ex/worldstate/" + name;
  const post = (method, body) => apiJson(url(method), {method:"POST", body:JSON.stringify(body)});
  const readable = text => typeof text === "string" && /^[\u3400-\u9fff，、（） ·]{1,64}$/u.test(text) && Boolean(text.trim());
  const text = (tag, value) => Object.assign(document.createElement(tag), {textContent:value});
  let config = {views:[]}, sources = new Map(), audiences = {}, draft, reloadId = 0, fieldsId = 0, previewId = 0;
  const frames = new Set();
  const notice = value => { el("Notice").textContent = value; };
  function clearPreview() {
    previewId++;
    el("Result").replaceChildren();
    for (const frame of frames) URL.revokeObjectURL(frame);
    frames.clear();
  }
  function attempt(fn) {
    return async () => {
      try { await fn(); }
      catch { notice("操作未完成，请刷新订阅后重试。"); }
    };
  }
  function check(parent, name, key, enabled, update) {
    const label = document.createElement("label"), input = document.createElement("input");
    input.type = "checkbox"; input.value = key; input.checked = enabled;
    input.onchange = () => update(input.checked);
    label.append(input, document.createTextNode(" " + name)); parent.append(label);
  }
  function describeSelection() {
    const names = draft.sources.map(s => sources.get(s.key)?.display?.name || s.key);
    el("Summary").textContent = names.length ? "已选来源：" + names.join("、") : "尚未选择内容";
  }
  async function showFields() {
    const key = el("Source").value, meta = sources.get(key), ticket = ++fieldsId;
    const selected = draft.sources.find(s => s.key === key);
    el("Fields").replaceChildren(); el("TTL").value = (selected?.ttl_ms ?? 1500) / 1000;
    let paths = meta?.fields || [];
    if (key.startsWith("ros:")) {
      try { paths = [...paths, ...(await post("fields",{key})).fields]; }
      catch { /* The declared and selected fields remain available while ROS is offline. */ }
    }
    if (ticket !== fieldsId) return;
    const all = new Set([...paths, ...(selected?.fields || [])]);
    let missing = false;
    for (const path of all) {
      const spec = meta?.display?.fields?.[path];
      if (!spec) missing = true;
      check(el("Fields"), spec?.[0] || path, path, selected?.fields.includes(path), on => {
        let row = draft.sources.find(s => s.key === key);
        if (!row) { row = {key, fields:[], ttl_ms:Math.round(Number(el("TTL").value)*1000)}; draft.sources.push(row); }
        row.fields = row.fields.filter(f => f !== path);
        if (on) row.fields.push(path);
        if (!row.fields.length) draft.sources = draft.sources.filter(s => s !== row);
        describeSelection();
      });
    }
    if (!el("Fields").childElementCount) el("Fields").append(text("p","暂无可选内容"));
    const unnamed = [...sources.values()].some(s => !s.display?.name);
    const notes = [];
    if (meta?.enabled === false) notes.push("来源尚未启用。");
    if (unnamed || missing || Object.values(audiences).some(v => !v))
      notes.push("待命名的来源和字段以技术名称显示，仍可勾选。");
    el("Diagnostics").textContent = notes.join("");
  }
  function select(view) {
    clearPreview(); notice("");
    draft = view ? structuredClone(view) : {id:"v_"+crypto.randomUUID().replaceAll("-",""), name:"", sources:[], consumers:[]};
    el("Name").value = readable(draft.name) ? draft.name : "";
    el("Name").placeholder = view && !readable(draft.name) ? "请为此订阅取一个中文名称" : "例如：机械臂状态";
    el("Delete").disabled = el("Preview").disabled = !view;
    el("Consumers").replaceChildren();
    for (const [id,name] of Object.entries(audiences)) {
      check(el("Consumers"), name || id, id, draft.consumers.includes(id), on => {
        draft.consumers = draft.consumers.filter(v => v !== id);
        if (on) draft.consumers.push(id);
      });
    }
    const menu = el("Source"); menu.replaceChildren();
    for (const [key,meta] of sources)
      menu.add(new Option(meta.display?.name || key, key));
    const first = draft.sources.find(s => sources.has(s.key));
    if (first) menu.value = first.key;
    showFields(); describeSelection();
  }
  async function reload(preferred) {
    const ticket = ++reloadId;
    const [next, catalog] = await Promise.all([apiJson(url("views")),apiJson(url("catalog"))]);
    if (ticket !== reloadId) return;
    config = next; sources = new Map(catalog.sources.map(s => [s.key,s]));
    audiences = {ex:"机器人决策模型",astrbot:"原会话助手"};
    for (const pid of catalog.consumers) audiences["plugin:"+pid] = catalog.consumer_names?.[pid];
    el("Views").replaceChildren();
    for (const view of next.views) {
      const button = text("button", readable(view.name) ? view.name : "待命名订阅");
      button.className = "btn btn-ghost"; button.onclick = () => select(view); el("Views").append(button);
    }
    if (!next.views.length) el("Views").textContent = "尚无订阅";
    select(next.views.find(v => v.id === preferred) || next.views[0]);
  }
  function format(value, unit) {
    if (Array.isArray(value)) return value.length ? value.slice(0,16).map(v => format(v,unit)).join("、") : "暂无记录";
    if (typeof value === "boolean") return value ? "是" : "否";
    if (typeof value === "number" && Number.isFinite(value)) {
      if (unit === "百分比") return (value*100).toLocaleString("zh-CN",{maximumFractionDigits:1})+"%";
      return value.toLocaleString("zh-CN",{maximumFractionDigits:3}) + unit;
    }
    return typeof value === "string" ? value : "暂无可读数据";
  }
  async function preview() {
    clearPreview();
    const ticket = previewId, id = draft.id;
    const data = await post("preview",{id});
    if (ticket !== previewId) return;
    for (const row of data.sources) {
      const meta = sources.get(row.key)?.display, panel = document.createElement("section");
      panel.append(text("h3", meta?.name || row.key)); el("Result").append(panel);
      if (row.reason) {
        const reason = {stale: "数据已过期，等待来源更新。", feedback_invalid: "关节反馈无效，请检查驱动。",
          no_sample: "等待首帧数据。", publisher_reloaded: "来源已重启，等待新数据。"};
        panel.append(text("p", reason[row.reason] || "暂时没有新数据。"));
        if (Number.isFinite(row.age_ms)) panel.append(text("small", "数据年龄 " + Math.round(row.age_ms) + " ms"));
        continue;
      }
      for (const [path,value] of Object.entries(row.values)) {
        const spec = meta?.fields?.[path] || [path, ""];
        if (path !== "image" || !value) { panel.append(text("p",spec[0]+"："+format(value,spec[1]))); continue; }
        try {
          const response = await managementFetch(url("image"),{method:"POST",headers:{"Content-Type":"application/json"},
            body:JSON.stringify({id,ref:value})});
          if (!response.ok || response.headers.get("Content-Type") !== "image/jpeg") throw Error();
          const blob = await response.blob();
          if (ticket !== previewId) return;
          const frame = URL.createObjectURL(blob), img = new Image();
          frames.add(frame); img.alt = (meta?.name || "相机")+"画面";
          img.onerror = () => img.replaceWith(text("p","相机画面暂时无法读取。"));
          img.src = frame; panel.append(img);
        } catch { panel.append(text("p","相机画面暂时无法读取。")); }
      }
    }
  }
  el("Source").onchange = showFields;
  el("TTL").oninput = () => {
    const row = draft.sources.find(s => s.key === el("Source").value);
    if (row) row.ttl_ms = Math.round(Number(el("TTL").value)*1000);
  };
  el("New").onclick = () => select(null);
  el("Refresh").onclick = attempt(() => reload(draft?.id));
  el("Preview").onclick = attempt(preview);
  el("Save").onclick = attempt(async () => {
    const name = el("Name").value.trim();
    if (!readable(name)) { notice("请填写便于识别的中文订阅名称。"); return; }
    if (!draft.sources.length) { notice("请选择至少一项订阅内容。"); return; }
    if (draft.sources.some(s => !(s.ttl_ms>=1 && s.ttl_ms<=60000))) { notice("数据有效期应大于零秒，最长六十秒。"); return; }
    await post("save",{revision:config.revision,view:{...draft,name}});
    await reload(draft.id); notice("订阅已保存");
  });
  el("Delete").onclick = attempt(async () => {
    if (!window.confirm("删除此订阅？")) return;
    await post("delete",{revision:config.revision,id:draft.id}); await reload(); notice("订阅已删除");
  });
  window.WorldstatePage = {enter:attempt(() => reload(draft?.id)),leave:clearPreview};
})();
