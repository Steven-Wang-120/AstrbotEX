(() => {
  const id = key => document.getElementById(key);
  const url = "/api/v1/ex/jetmax/machine";
  const form = id("machineSettings");
  const notice = id("machineNotice");
  const axes = {arm_base: "底座", arm_shoulder: "大臂", arm_elbow: "小臂", gripper: "夹爪"};
  const errors = {
    profile_changed: "配置已有更新。重新进入本页后再修改。",
    stop_runtime_first: "请停止运行时后保存。",
    wrist_calibration_missing: "腕摄未完成标定。可选自动适配或仅 Gemini。"
  };
  let revision, loading = false, dirty = false;
  function row(title, info, value, online) {
    const line = document.createElement("div");
    line.className = "machine-row";
    const name = document.createElement("strong"), note = document.createElement("small");
    const detail = document.createElement("span");
    name.textContent = title;
    note.textContent = info;
    detail.textContent = value;
    if (online) detail.className = "is-online";
    line.append(name, note, detail);
    return line;
  }
  function show(data) {
    id("machineNav").hidden = !data.installed;
    form.hidden = !data.installed;
    if (!data.installed) {
      id("machineStatus").textContent = "未安装支持板载抓取的 JetMax 配置。";
      return;
    }
    const host = data.host === "onboard" ? "板载规划" : "工作站核对";
    const mode = data.mode === "observe" ? "仅观察" : "已配置动作";
    id("machineStatus").textContent = [data.serial, host, mode,
      data.exposure ? "曝光时序已核验" : "曝光时序待现场核验"].join("　·　");
    const count = data.cameras.filter(c => c.online).length;
    id("machineCount").textContent = count + " / " + data.cameras.length + " 路在线";
    id("machineCameras").replaceChildren(...data.cameras.map(c =>
      row(c.name, c.topic, (!c.enabled ? "停用" : c.online ? "在线" : "无新帧") +
        " · " + (!c.calibrated ? "待标定" : c.paired ? "曝光已配对" : "已标定"), c.online)));
    id("machineAxes").replaceChildren(...Object.entries(axes).map(([key, label]) =>
      row(label, "", data.limits[key].join(" – ") + (key === "gripper" ? "°" : " raw"))));
    id("machineOpen").textContent = data.preopen + "°";
    if (!dirty) {
      revision = data.revision;
      for (const key of ["vision_mode", "lift_mm", "extra_deg"]) form.elements[key].value = data[key];
    }
  }
  async function refresh() {
    if (loading) return;
    loading = true;
    try {
      show(await apiJson(url, {cache: "no-store", signal: AbortSignal.timeout(5000)}));
    } catch {
      id("machineStatus").textContent = "无法读取机器配置，设备状态待核实。";
      id("machineCount").textContent = "状态未知";
      id("machineCameras").replaceChildren();
    } finally { loading = false; }
  }
  form.oninput = () => { dirty = true; notice.textContent = "修改未保存"; };
  form.onsubmit = async event => {
    event.preventDefault();
    const values = new FormData(form);
    const button = form.querySelector("button");
    button.disabled = true;
    try {
      const data = await apiJson(url, {method: "POST", body: JSON.stringify({
        revision, vision_mode: values.get("vision_mode"),
        extra_deg: Number(values.get("extra_deg")), lift_mm: Number(values.get("lift_mm"))
      })});
      dirty = false;
      show(data);
      notice.textContent = "已保存。请重新启动采集进程。";
    } catch (error) {
      notice.textContent = errors[error.message] || "保存未确认，请核对配置和运行状态。";
    } finally { button.disabled = false; }
  };
  window.MachinePage = {enter() { dirty = false; refresh(); }};
  refresh();
  setInterval(() => { if (!document.hidden && id("page-machine").classList.contains("active")) refresh(); }, 2000);
})();
