const byId = (id) => document.getElementById(id);
const loading = byId("loading");
const loginPanel = byId("login-panel");
const sendPanel = byId("send-panel");
const account = byId("account");
const username = byId("username");
const password = byId("password");
const loginButton = byId("login-button");
const logoutButton = byId("logout");
const remember = byId("remember");
const passwordPanel = byId("password-panel");
const passwordForm = byId("password-form");
const passwordButton = byId("to-password");
const currentPassword = byId("current-password");
const newPassword = byId("new-password");
const confirmPassword = byId("confirm-password");
const message = byId("message");
const count = byId("count");
const sendButton = byId("send-button");
const adminPanel = byId("admin-panel");
const repliesPanel = byId("replies-panel");
const replyList = byId("reply-list");
const refreshReplies = byId("refresh-replies");
const moreReplies = byId("more-replies");
const replyDate = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
const editor = byId("teacher-editor");
const teacherPassword = byId("teacher-password");
const teacherReset = byId("teacher-reset");
const teacherList = byId("teacher-list");
const issuedPassword = byId("issued-password");
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const spring = "linear(0, .115 8%, .435 16%, .78 26%, 1.022 36%, 1.079 46%, 1.055 57%, 1.021 68%, .997 80%, .998 90%, 1)";
const easing = CSS.supports("animation-timing-function", spring) ? spring : "ease-out";
const reveals = new WeakMap();
const visibilityAnimations = new WeakMap();

const MAX_MESSAGE_LENGTH = 500;
let currentUser = null;
let activePanel = loading;
let returnFromPassword = sendPanel;
let teachers = [];
let editing = null;
let savingTeacher = false;
let attempt = null;
let sending = false;
let loggingOut = false;
let changingPassword = false;
let nextReply = null;
let replyLoad = null;

function status(id, text = "", tone = "") {
  const element = byId(id);
  const changed = element.textContent !== text || element.dataset.tone !== tone;
  element.textContent = text;
  element.dataset.tone = tone;
  if (changed && text) animate(element, [
    { opacity: .45, transform: "translateY(4px)" }, { opacity: 1, transform: "translateY(0)" },
  ], 300);
}

function animate(element, frames, duration = 420) {
  if (reducedMotion.matches || typeof element.animate !== "function") return null;
  return element.animate(frames, { duration, easing });
}

function reveal(element, visible) {
  if ((reveals.get(element) ?? !element.hidden) === visible) return;
  reveals.set(element, visible);
  visibilityAnimations.get(element)?.cancel();
  element.inert = !visible;
  element.classList.toggle("leaving", !visible);
  if (visible) element.hidden = false;
  const shown = { opacity: 1, transform: "translateY(0) scale(1)" };
  const tucked = { opacity: 0, transform: "translateY(9px) scale(.985)" };
  const effect = animate(element, visible ? [tucked, shown] : [shown, tucked], visible ? 420 : 260);
  const finish = () => {
    element.hidden = !visible;
    element.classList.remove("leaving");
  };
  if (effect) {
    visibilityAnimations.set(element, effect);
    effect.onfinish = finish;
  } else {
    finish();
  }
}

function showPanel(panel) {
  if (panel === activePanel) return;
  reveal(activePanel, false);
  activePanel = panel;
  reveal(panel, true);
}

async function api(path, method = "GET", data) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 12000);
  try {
    const response = await fetch("/api/" + path, {
      method,
      credentials: "same-origin",
      cache: "no-store",
      signal: controller.signal,
      headers: data === undefined ? undefined : { "Content-Type": "application/json" },
      body: data === undefined ? undefined : JSON.stringify(data),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => null);
      const error = new Error(payload?.error ?? "http_error");
      error.status = response.status;
      throw error;
    }
    return response.status === 204 ? null : await response.json();
  } finally {
    clearTimeout(timeout);
  }
}

function normalizedMessage() {
  return message.value.replace(/\r\n?/g, "\n").trim();
}

function validNewPassword(value) {
  const length = Array.from(value).length;
  return length >= 8 && length <= 128 && value.trim() !== "";
}

function refreshComposer() {
  const length = Array.from(normalizedMessage()).length;
  const accountBusy = savingTeacher || loggingOut || changingPassword;
  count.textContent = length + " / " + MAX_MESSAGE_LENGTH;
  count.dataset.tone = length > MAX_MESSAGE_LENGTH ? "error" : "";
  sendButton.disabled = sending || accountBusy || length === 0 || length > MAX_MESSAGE_LENGTH;
  logoutButton.disabled = sending || accountBusy;
  passwordButton.disabled = sending || accountBusy;
  byId("to-send").disabled = accountBusy;
  byId("to-admin").disabled = accountBusy;
  byId("to-replies").disabled = accountBusy;
  message.readOnly = sending || loggingOut;
}

function clearDraft() {
  message.value = "";
  attempt = null;
  status("send-status");
  refreshComposer();
}

function showLogin(text = "", focus = false, tone = "error") {
  reveal(account, false);
  replyLoad = null;
  nextReply = null;
  replyList.replaceChildren();
  moreReplies.hidden = true;
  closeEditor();
  hideIssuedPassword();
  teachers = [];
  teacherList.replaceChildren();
  clearPasswordForm();
  showPanel(loginPanel);
  password.value = "";
  remember.checked = false;
  status("login-status", text, text ? tone : "");
  if (focus) username.focus();
}

function showAccount(teacher, focus = false) {
  if (currentUser && currentUser.username !== teacher.username) clearDraft();
  currentUser = teacher;
  byId("account-name").textContent = teacher.displayName;
  reveal(account, true);
  byId("to-admin").hidden = teacher.role !== "super_admin";
  status("login-status");
  refreshComposer();
  selectPage(teacher.role === "super_admin" ? adminPanel : sendPanel, focus);
}

function selectPage(panel, focus = true) {
  if (panel === adminPanel && currentUser?.role !== "super_admin") return;
  if (panel !== passwordPanel) clearPasswordForm();
  if (panel !== adminPanel) {
    closeEditor();
    hideIssuedPassword();
  }
  for (const [button, section] of [
    [byId("to-send"), sendPanel], [byId("to-replies"), repliesPanel],
    [byId("to-admin"), adminPanel], [passwordButton, passwordPanel],
  ]) {
    if (panel === section) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  showPanel(panel);
  if (panel === adminPanel) {
    if (focus) byId("admin-heading").focus();
    loadTeachers();
  } else if (panel === repliesPanel) {
    if (focus) byId("replies-heading").focus();
    loadReplies();
  } else if (panel === passwordPanel) {
    byId("password-username").value = currentUser.username;
    if (focus) currentPassword.focus();
  } else if (focus) {
    message.focus();
  }
}

byId("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (loginButton.disabled) return;
  loginButton.disabled = true;
  status("login-status", "正在登录…");
  try {
    const teacher = await api("login", "POST", {
      username: username.value,
      password: password.value,
      remember: remember.checked,
    });
    password.value = "";
    showAccount(teacher, true);
  } catch (error) {
    if (error.status === 401) {
      password.value = "";
      status("login-status", "账号或密码不正确。", "error");
      password.focus();
    } else if (error.status === 429) {
      status("login-status", "尝试次数过多，请稍等一分钟再登录。", "error");
    } else {
      status("login-status", "暂时无法登录，请检查网络后重试。", "error");
    }
  } finally {
    loginButton.disabled = false;
  }
});

logoutButton.addEventListener("click", async () => {
  loggingOut = true;
  refreshComposer();
  try {
    await api("logout", "POST");
    currentUser = null;
    username.value = "";
    clearDraft();
    showLogin("", true);
  } catch {
    const statusId = activePanel === adminPanel ? "admin-status"
      : activePanel === passwordPanel ? "password-status"
      : activePanel === repliesPanel ? "replies-status" : "send-status";
    status(statusId, "退出失败，请稍后重试。", "error");
  } finally {
    loggingOut = false;
    refreshComposer();
  }
});

byId("to-send").addEventListener("click", () => selectPage(sendPanel));
byId("to-admin").addEventListener("click", () => selectPage(adminPanel));
byId("to-replies").addEventListener("click", () => selectPage(repliesPanel));
refreshReplies.addEventListener("click", () => loadReplies());
moreReplies.addEventListener("click", () => loadReplies(nextReply));

function replyRow(reply) {
  const row = document.createElement("li");
  row.className = "reply-row";
  const time = document.createElement("time");
  time.dateTime = new Date(reply.createdAt).toISOString();
  time.textContent = replyDate.format(reply.createdAt);
  const body = document.createElement("p");
  body.className = "reply-body";
  body.textContent = reply.body;
  const original = document.createElement("details");
  original.className = "reply-original";
  const summary = document.createElement("summary");
  summary.textContent = "查看原通知（" + replyDate.format(reply.messageCreatedAt) + "）";
  const originalBody = document.createElement("p");
  originalBody.className = "reply-body";
  originalBody.textContent = reply.messageBody;
  original.append(summary, originalBody);
  row.append(time, body, original);
  return row;
}

async function loadReplies(before = null) {
  const owner = currentUser;
  const load = {};
  replyLoad = load;
  refreshReplies.disabled = moreReplies.disabled = true;
  status("replies-status", "正在加载…");
  try {
    const { items, nextBefore } = await api(before === null ? "replies" : "replies?before=" + before);
    if (replyLoad !== load || owner !== currentUser || activePanel !== repliesPanel) return;
    const rows = items.map(replyRow);
    if (before === null) replyList.replaceChildren(...rows);
    else replyList.append(...rows);
    nextReply = nextBefore;
    moreReplies.hidden = nextReply === null;
    status("replies-status", replyList.childElementCount ? "" : "还没有教室回复。");
  } catch (error) {
    if (replyLoad !== load || owner !== currentUser || activePanel !== repliesPanel) return;
    if (error.status === 401) showLogin("登录已失效，请重新登录。", true);
    else status("replies-status", "无法加载回复，请重试。", "error");
  } finally {
    if (replyLoad === load) refreshReplies.disabled = moreReplies.disabled = false;
  }
}

function clearPasswordForm() {
  passwordForm.reset();
  status("password-status");
}

passwordButton.addEventListener("click", () => {
  if (!currentUser || activePanel === passwordPanel) return;
  returnFromPassword = activePanel;
  selectPage(passwordPanel);
});
byId("cancel-password").addEventListener("click", () => selectPage(returnFromPassword));

passwordForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (changingPassword || loggingOut) return;
  if (!validNewPassword(newPassword.value)) {
    status("password-status", "请输入 8 至 128 个字符的密码。", "error");
    newPassword.focus();
    return;
  }
  if (newPassword.value !== confirmPassword.value) {
    status("password-status", "两次输入的新密码不一致。", "error");
    confirmPassword.focus();
    return;
  }

  changingPassword = true;
  refreshComposer();
  byId("save-password").disabled = true;
  byId("cancel-password").disabled = true;
  status("password-status", "正在修改密码…");
  try {
    await api("password", "POST", { currentPassword: currentPassword.value, newPassword: newPassword.value });
    username.value = currentUser.username;
    showLogin("密码已更新，请用新密码登录。", true, "success");
  } catch (error) {
    if (error.status === 401) {
      showLogin("登录已失效，请重新登录。", true);
    } else if (error.message === "incorrect_current_password") {
      status("password-status", "当前密码不正确。", "error");
      currentPassword.value = "";
      currentPassword.focus();
    } else if (error.message === "invalid_password") {
      status("password-status", "请输入 8 至 128 个可显示字符。", "error");
      newPassword.focus();
    } else if (error.status === 429) {
      status("password-status", "尝试次数过多，请稍等一分钟再试。", "error");
    } else {
      status("password-status", "暂未确认修改结果，请重新登录确认。", "error");
    }
  } finally {
    changingPassword = false;
    refreshComposer();
    byId("save-password").disabled = false;
    byId("cancel-password").disabled = false;
  }
});

message.addEventListener("input", () => {
  if (byId("send-status").dataset.tone === "success") status("send-status");
  refreshComposer();
});

byId("send-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const body = normalizedMessage();
  if (sending || loggingOut || !body || Array.from(body).length > MAX_MESSAGE_LENGTH) return;
  if (!attempt || attempt.body !== body) {
    attempt = { body, requestId: crypto.randomUUID() };
  }

  sending = true;
  sendButton.textContent = "正在提交…";
  status("send-status");
  refreshComposer();
  try {
    await api("messages", "POST", attempt);
    clearDraft();
    status("send-status", "已提交", "success");
  } catch (error) {
    if (error.status === 401) {
      showLogin("登录已失效，请重新登录后提交。", true);
    } else if (error.message === "invalid_message") {
      status("send-status", "通知需为 1 至 500 字的可显示文字。", "error");
    } else if (error.status === 409) {
      status("send-status", "提交编号冲突，请修改内容后重新发送。", "error");
    } else {
      status("send-status", "暂未确认提交结果。可以再次点击发送通知。", "error");
    }
  } finally {
    sending = false;
    sendButton.textContent = "发送通知";
    refreshComposer();
  }
});

function closeEditor() {
  editing = null;
  teacherPassword.value = "";
  reveal(editor, false);
}

function hideIssuedPassword() {
  byId("issued-username").textContent = "";
  byId("issued-value").textContent = "";
  reveal(issuedPassword, false);
}

function openEditor(teacher = null) {
  if (savingTeacher) return;
  hideIssuedPassword();
  editing = teacher;
  byId("editor-heading").textContent = teacher ? "编辑教师" : "添加教师";
  byId("teacher-login").value = teacher?.username ?? "";
  byId("teacher-name").value = teacher?.displayName ?? "";
  byId("teacher-active").checked = teacher?.active ?? true;
  teacherPassword.value = "";
  teacherReset.checked = false;
  teacherReset.disabled = false;
  byId("teacher-password-label").textContent = teacher ? "新密码" : "初始密码";
  byId("teacher-password-hint").textContent = teacher
    ? "8 至 128 个字符，留空保留原密码。"
    : "8 至 128 个字符，留空生成随机密码。";
  byId("reset-choice").hidden = !teacher;
  status("admin-status");
  reveal(editor, true);
  byId("teacher-login").focus();
}

function renderTeachers() {
  const rows = teachers.map((teacher) => {
    const item = document.createElement("li");
    item.className = "teacher-row";
    const identity = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = teacher.displayName;
    const usernameLabel = document.createElement("span");
    usernameLabel.className = "teacher-username";
    usernameLabel.textContent = teacher.username;
    identity.append(name, usernameLabel);
    const flag = document.createElement("span");
    flag.className = "teacher-state";
    flag.dataset.active = teacher.active;
    flag.textContent = teacher.active ? "可登录" : "已停用";
    const edit = document.createElement("button");
    edit.className = "secondary compact";
    edit.type = "button";
    edit.textContent = "编辑";
    edit.setAttribute("aria-label", "编辑 " + teacher.displayName);
    edit.addEventListener("click", () => openEditor(teacher));
    item.append(identity, flag, edit);
    return item;
  });
  teacherList.replaceChildren(...rows);
  if (rows.length) animate(teacherList, [
    { opacity: .25, transform: "translateY(6px)" }, { opacity: 1, transform: "translateY(0)" },
  ], 340);
}

async function loadTeachers() {
  if (savingTeacher) return;
  const owner = currentUser;
  status("admin-status", "正在读取教师账号…");
  try {
    const result = await api("admin/teachers");
    if (owner !== currentUser || activePanel !== adminPanel) return;
    teachers = result.teachers;
    renderTeachers();
    status("admin-status", teachers.length ? "" : "还没有教师账号。");
  } catch (error) {
    if (owner !== currentUser || activePanel !== adminPanel) return;
    if (error.status === 401) showLogin("登录已失效，请重新登录。", true);
    else status("admin-status", "无法读取教师账号，请重新打开教师管理。", "error");
  }
}

byId("add-teacher").addEventListener("click", () => openEditor());
teacherPassword.addEventListener("input", () => {
  teacherReset.disabled = teacherPassword.value !== "";
  if (teacherReset.disabled) teacherReset.checked = false;
});
byId("cancel-edit").addEventListener("click", () => {
  closeEditor();
  byId("add-teacher").focus();
});
byId("hide-password").addEventListener("click", () => {
  hideIssuedPassword();
  byId("add-teacher").focus();
});

byId("copy-password").addEventListener("click", async () => {
  const credential = byId("issued-value").textContent;
  try {
    await navigator.clipboard.writeText(byId("issued-username").textContent + "\n密码 " + credential);
    status("admin-status", "登录凭据已复制。", "success");
  } catch {
    status("admin-status", "无法使用剪贴板，请手动选中并复制。", "error");
  }
});

editor.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (savingTeacher || activePanel !== adminPanel) return;
  if (teacherPassword.value !== "" && !validNewPassword(teacherPassword.value)) {
    status("admin-status", "请输入 8 至 128 个字符的密码。", "error");
    teacherPassword.focus();
    return;
  }
  const target = editing;
  const owner = currentUser;
  const data = {
    username: byId("teacher-login").value,
    displayName: byId("teacher-name").value,
    active: byId("teacher-active").checked,
    password: teacherPassword.value,
  };
  if (target) {
    data.id = target.id;
    data.resetPassword = teacherReset.checked;
  }
  savingTeacher = true;
  refreshComposer();
  byId("save-teacher").disabled = true;
  byId("cancel-edit").disabled = true;
  status("admin-status", "正在保存…");
  try {
    const result = await api("admin/teachers", target ? "PATCH" : "POST", data);
    if (owner !== currentUser || activePanel !== adminPanel) return;
    teachers = [...teachers.filter((teacher) => teacher.id !== result.teacher.id), result.teacher]
      .sort((left, right) => left.username.localeCompare(right.username));
    renderTeachers();
    closeEditor();
    if (result.password) {
      byId("issued-username").textContent = "账号 " + result.teacher.username;
      byId("issued-value").textContent = result.password;
      reveal(issuedPassword, true);
      byId("copy-password").focus();
    } else {
      byId("add-teacher").focus();
    }
    status("admin-status", "教师账号已保存。", "success");
  } catch (error) {
    if (owner !== currentUser || activePanel !== adminPanel) return;
    if (error.status === 401) {
      showLogin("登录已失效，请重新登录。", true);
    } else if (error.status === 409) {
      status("admin-status", "该登录账号已被使用，请更换。", "error");
      byId("teacher-login").focus();
    } else if (error.message === "invalid_teacher") {
      status("admin-status", "请检查账号格式和显示姓名。姓名最多 40 字。", "error");
    } else if (error.message === "invalid_password") {
      status("admin-status", "请输入 8 至 128 个可显示字符。", "error");
      teacherPassword.focus();
    } else {
      status("admin-status", "保存结果未确认。重新打开教师管理可查看账号状态。", "error");
    }
  } finally {
    savingTeacher = false;
    refreshComposer();
    byId("save-teacher").disabled = false;
    byId("cancel-edit").disabled = false;
  }
});

api("session").then((teacher) => showAccount(teacher)).catch((error) => {
  showLogin(error.status === 401 ? "" : "暂时无法连接，可以直接重试登录。");
});
