(() => {
  const byId = id => document.getElementById(id);
  const form = byId("authForm");
  const username = byId("username");
  const password = byId("password");
  const confirm = byId("confirmPassword");
  const error = byId("authError");
  const submit = byId("submit");
  const retry = byId("retry");
  let setup;
  const messages = {
    invalid_account: "请填写有效的用户名和密码。",
    password_mismatch: "两次输入的密码不一致，请重新确认。",
    weak_password: "密码至少 8 位，需包含大小写字母和数字。",
    invalid_login: "用户名或密码错误，请重试。",
    too_many_attempts: "尝试次数过多，请稍后再试。",
    already_configured: "管理员已创建，请使用已有账号登录。",
    setup_required: "请先创建管理员账号。",
    invalid_host_or_origin: "请从已配置的管理地址访问。",
  };

  async function request(route, body) {
    const response = await fetch("/api/auth/" + route, {
      method: body ? "POST" : "GET",
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
      signal: AbortSignal.timeout(15000),
      ...(body && { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
    });
    return response.json();
  }

  function showForm(first) {
    setup = first;
    document.title = "AstrEX · " + (first ? "创建管理员账号" : "登录");
    byId("title").textContent = first ? "创建管理员账号" : "登录控制台";
    byId("intro").textContent = first ? "首次使用 AstrEX，请设置管理员账号和密码。" : "欢迎回来，请使用管理员账号登录。";
    byId("passwordHint").hidden = byId("confirmation").hidden = !first;
    confirm.required = first;
    confirm.disabled = !first;
    password.autocomplete = first ? "new-password" : "current-password";
    password.placeholder = first ? "请设置密码" : "请输入密码";
    username.placeholder = first ? "请设置用户名" : "请输入用户名";
    if (first) password.setAttribute("aria-describedby", "passwordHint");
    else password.removeAttribute("aria-describedby");
    byId("submitText").textContent = first ? "注册并进入" : "登录";
    form.hidden = false;
  }

  async function load() {
    retry.hidden = true;
    try {
      const status = await request("status");
      if (!status.ok) throw new Error();
      if (status.authenticated) return location.reload();
      showForm(status.setup_required);
    } catch {
      byId("title").textContent = "暂时无法连接";
      byId("intro").textContent = "请检查服务状态和管理地址，然后重试。";
      retry.hidden = false;
    }
  }

  for (const toggle of form.querySelectorAll(".reveal")) {
    toggle.addEventListener("click", () => {
      const input = byId(toggle.getAttribute("aria-controls"));
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      toggle.setAttribute("aria-pressed", String(show));
      toggle.setAttribute("aria-label", (show ? "隐藏" : "显示") + (input === confirm ? "确认密码" : "密码"));
    });
  }
  form.addEventListener("input", () => { error.textContent = ""; });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const value = password.value;
    if (!username.value.trim()) {
      error.textContent = "请输入用户名。";
      return username.focus();
    }
    if (setup && (Array.from(value).length < 8 || !/[a-z]/.test(value) || !/[A-Z]/.test(value) || !/\p{Nd}/u.test(value))) {
      error.textContent = messages.weak_password;
      return password.focus();
    }
    if (setup && value !== confirm.value) {
      error.textContent = messages.password_mismatch;
      return confirm.focus();
    }
    error.textContent = "";
    submit.disabled = true;
    try {
      const body = { username: username.value.trim(), password: value };
      if (setup) body.confirm_password = confirm.value;
      const result = await request(setup ? "setup" : "login", body);
      if (result.ok) {
        password.value = confirm.value = "";
        if ((await request("status")).authenticated) return location.reload();
        error.textContent = "未能保存登录状态，请允许此站点使用 Cookie 后重试。";
        showForm(false);
      } else {
        if (result.code === "already_configured" || result.code === "setup_required") {
          password.value = confirm.value = "";
          showForm(result.code === "setup_required");
        }
        error.textContent = messages[result.code] || "暂时无法登录，请稍后重试。";
      }
    } catch {
      error.textContent = "连接失败，请检查网络后重试。";
    } finally {
      submit.disabled = false;
    }
  });
  retry.addEventListener("click", load);
  window.addEventListener("pageshow", event => { if (event.persisted) load(); });
  load();
})();
