const state = { configs: [], editing: null };
const elements = {
  invoice: document.querySelector("#invoiceConfigs"),
  multimodal: document.querySelector("#multimodalConfigs"),
  dialog: document.querySelector("#modelDialog"),
  form: document.querySelector("#modelForm"),
  title: document.querySelector("#dialogTitle"),
  close: document.querySelector("#closeModelDialog"),
  cancel: document.querySelector("#cancelModelDialog"),
  toast: document.querySelector("#toast"),
};

async function api(url, options = {}) {
  const response = await fetch(url, { headers: { "Content-Type": "application/json", ...(options.headers || {}) }, ...options });
  if (!response.ok) {
    let message = `请求失败 (${response.status})`;
    try { message = (await response.json()).detail || message; } catch (_) {}
    throw new Error(message);
  }
  return response.status === 204 ? null : response.json();
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[char]);
}

function showToast(message, error = false) {
  elements.toast.textContent = message;
  elements.toast.classList.toggle("error", error);
  elements.toast.classList.add("visible");
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => elements.toast.classList.remove("visible"), 2800);
}

function typeLabel(type) { return type === "invoice" ? "发票模型" : "多模态模型"; }

function renderConfig(config) {
  const credentials = [config.api_key_configured ? "API Key 已配置" : "API Key 未配置", config.secret_key_configured ? "Secret Key 已配置" : "无 Secret Key"];
  return `<article class="model-card ${config.enabled ? "active-model" : ""}" data-id="${config.id}">
    <div class="model-card-header"><div><h3>${escapeHtml(config.name)}</h3><p>${escapeHtml(config.provider)}</p></div>
      <span class="model-status ${config.enabled ? "model-status-active" : ""}">${config.enabled ? "当前启用" : "未启用"}</span></div>
    <dl class="model-details">
      <dt>模型/服务</dt><dd>${escapeHtml(config.model_name || "未填写")}</dd>
      <dt>Base URL</dt><dd>${escapeHtml(config.base_url || "默认地址")}</dd>
      <dt>区域 / App ID</dt><dd>${escapeHtml([config.region, config.app_id].filter(Boolean).join(" · ") || "未填写")}</dd>
      <dt>凭据</dt><dd>${credentials.map((item) => `<span class="credential-chip ${item.includes("未配置") || item.includes("无 ") ? "credential-missing" : ""}">${item}</span>`).join(" ")}</dd>
    </dl>
    <div class="model-card-actions">
      <button class="button button-small button-secondary" data-action="test">测试连接</button>
      ${config.enabled ? "" : `<button class="button button-small button-primary" data-action="activate">启用此配置</button>`}
      <button class="button button-small button-ghost" data-action="edit">编辑</button>
      <button class="button button-small button-danger" data-action="delete">删除</button>
    </div>
  </article>`;
}

function render() {
  for (const type of ["invoice", "multimodal"]) {
    const target = elements[type];
    const configs = state.configs.filter((config) => config.model_type === type);
    target.innerHTML = configs.length ? configs.map(renderConfig).join("") : '<div class="empty-state">还没有配置，点击右上角添加</div>';
  }
}

async function load() {
  state.configs = (await api("/api/model-configs")).configs;
  render();
}

function resetForm(type, config = null) {
  state.editing = config;
  elements.form.reset();
  elements.form.elements.model_type.value = type;
  elements.form.elements.id.value = config?.id || "";
  elements.title.textContent = config ? `编辑${typeLabel(type)}` : `添加${typeLabel(type)}`;
  if (config) {
    for (const key of ["name", "provider", "base_url", "model_name", "app_id", "region"]) elements.form.elements[key].value = config[key] || "";
    elements.form.elements.api_key.placeholder = config.api_key_configured ? "已保存，留空表示不修改" : "尚未配置，请填写";
    elements.form.elements.secret_key.placeholder = config.secret_key_configured ? "已保存，留空表示不修改" : "尚未配置，请填写";
  } else {
    elements.form.elements.api_key.placeholder = "新建时填写；编辑时留空表示不修改";
    elements.form.elements.secret_key.placeholder = "新建时填写；编辑时留空表示不修改";
  }
  elements.dialog.showModal();
}

document.addEventListener("click", async (event) => {
  const addButton = event.target.closest("[data-add]");
  if (addButton) { resetForm(addButton.dataset.add); return; }
  const action = event.target.closest("[data-action]");
  if (!action) return;
  const card = action.closest("[data-id]");
  const config = state.configs.find((item) => item.id === Number(card.dataset.id));
  try {
    if (action.dataset.action === "activate") {
      await api(`/api/model-configs/${config.id}/activate`, { method: "POST" });
      showToast(`已启用“${config.name}”`);
    } else if (action.dataset.action === "test") {
      action.disabled = true;
      action.textContent = "测试中…";
      const result = await api(`/api/model-configs/${config.id}/test`, { method: "POST" });
      if (!result.ok) throw new Error(result.message || "模型测试失败");
      showToast(`“${config.name}”连接成功（${result.latency_ms ?? "?"} ms）`);
    } else if (action.dataset.action === "edit") {
      resetForm(config.model_type, config);
      return;
    } else if (action.dataset.action === "delete") {
      if (!confirm(`确定删除模型配置“${config.name}”吗？`)) return;
      await api(`/api/model-configs/${config.id}`, { method: "DELETE" });
      showToast("模型配置已删除");
    }
    await load();
  } catch (error) {
    if (action.dataset.action === "test") {
      action.disabled = false;
      action.textContent = "测试连接";
    }
    showToast(error.message, true);
  }
});

elements.form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const formData = new FormData(elements.form);
  const type = formData.get("model_type");
  const payload = { name: formData.get("name"), provider: formData.get("provider"), base_url: formData.get("base_url"), model_name: formData.get("model_name"), app_id: formData.get("app_id"), region: formData.get("region"), activate: formData.get("activate") === "on" };
  const apiKey = formData.get("api_key");
  const secretKey = formData.get("secret_key");
  if (!state.editing || apiKey) payload.api_key = apiKey;
  if (!state.editing || secretKey) payload.secret_key = secretKey;
  try {
    if (state.editing) await api(`/api/model-configs/${state.editing.id}`, { method: "PUT", body: JSON.stringify(payload) });
    else await api("/api/model-configs", { method: "POST", body: JSON.stringify({ model_type: type, ...payload }) });
    elements.dialog.close();
    showToast("模型配置已保存");
    await load();
  } catch (error) { showToast(error.message, true); }
});

elements.close.addEventListener("click", () => elements.dialog.close());
elements.cancel.addEventListener("click", () => elements.dialog.close());
load().catch((error) => showToast(error.message, true));
