(() => {
  const panel = document.getElementById("jointAccess");
  const notice = document.getElementById("jointNotice");
  const endpoint = "/api/v1/ex/jetmax/joints";
  const names = {arm_base: "底座", arm_shoulder: "大臂", arm_elbow: "小臂", gripper: "夹爪"};
  const hints = {
    plugin_inactive: "请启动关节插件和运行时", plugin_read_only: "插件配置为只读",
    driver_fault: "驱动故障", driver_read_only: "驱动只读或未配置",
    missing_limits: "缺少限位", missing: "等待状态", stale: "反馈过期",
    feedback_invalid: "反馈无效", busy: "动作进行中",
    joint_revision_conflict: "权限已在其他窗口更新，请核对后重试"
  };
  const controls = {};
  let revision, writing = false, fetching = false, generation = 0;
  for (const [joint, label] of Object.entries(names)) {
    const row = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = label;
    const button = document.createElement("button");
    button.type = "button";
    button.setAttribute("role", "switch");
    button.setAttribute("aria-label", label + "允许运动");
    button.disabled = true;
    const detail = document.createElement("small");
    detail.id = "jointInfo-" + joint;
    button.setAttribute("aria-describedby", detail.id);
    button.onclick = () => change(joint, button.getAttribute("aria-checked") !== "true");
    row.append(title, button, detail);
    document.getElementById("jointList").append(row);
    controls[joint] = {button, detail};
  }
  function render(data) {
    panel.hidden = !data.installed;
    revision = data.revision;
    for (const [joint, {button, detail}] of Object.entries(controls)) {
      const row = data.joints[joint];
      button.setAttribute("aria-checked", String(row.allowed));
      button.textContent = row.allowed ? "已允许" : "已锁定";
      button.disabled = writing || (!row.allowed && !!row.reason);
      const age = row.age_ms == null ? "" : " · " + row.age_ms + " ms";
      detail.textContent = (hints[row.reason] || row.reason || (joint === "gripper" ? "PWM 回执" : "反馈正常")) + age;
    }
  }
  async function refresh() {
    if (writing || fetching || document.hidden || !document.querySelector("#page-core.active")) return;
    fetching = true;
    const ticket = generation;
    try {
      const data = await apiJson(endpoint, {cache: "no-store", signal: AbortSignal.timeout(6000)});
      if (ticket === generation) {
        render(data);
        if (notice.dataset.offline) notice.textContent = "";
        delete notice.dataset.offline;
      }
    } catch {
      if (ticket === generation) {
        notice.dataset.offline = "1";
        notice.textContent = "连接中断，权限状态待核对。";
        for (const {button, detail} of Object.values(controls)) {
          button.disabled = true;
          detail.textContent = "状态过期";
        }
      }
    } finally { fetching = false; }
  }
  async function change(joint, allowed) {
    if (writing) return;
    writing = true;
    generation++;
    for (const {button} of Object.values(controls)) button.disabled = true;
    notice.textContent = "等待 EX 确认…";
    try {
      const data = await apiJson(endpoint, {method: "POST", signal: AbortSignal.timeout(8000),
        body: JSON.stringify({joint, allowed, revision})});
      writing = false;
      render(data);
      notice.textContent = allowed ? "" : "已禁止新动作，进行中的动作请核对停止回执。";
    } catch (error) {
      notice.textContent = hints[error.message] || "尚未确认变更，正在重新读取权限。";
    } finally {
      writing = false;
      refresh();
    }
  }
  refresh();
  setInterval(refresh, 1500);
})();
