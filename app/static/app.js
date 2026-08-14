const state = {
  person: "",
  data: null,
  selectedOrders: new Set(),
  selectedInvoices: new Set(),
  scanPollTimer: null,
  completedScanJob: "",
  scanJob: null,
  history: [],
};

const elements = {
  personSelect: document.querySelector("#personSelect"),
  scanButton: document.querySelector("#scanButton"),
  clearResultsButton: document.querySelector("#clearResultsButton"),
  refreshButton: document.querySelector("#refreshButton"),
  confirmBatchButton: document.querySelector("#confirmBatchButton"),
  summary: document.querySelector("#summary"),
  matches: document.querySelector("#matches"),
  pendingOrders: document.querySelector("#pendingOrders"),
  pendingInvoices: document.querySelector("#pendingInvoices"),
  orderCount: document.querySelector("#orderCount"),
  invoiceCount: document.querySelector("#invoiceCount"),
  selectionSummary: document.querySelector("#selectionSummary"),
  bulkCategory: document.querySelector("#bulkCategory"),
  bulkMatchButton: document.querySelector("#bulkMatchButton"),
  clearSelectionButton: document.querySelector("#clearSelectionButton"),
  previewDialog: document.querySelector("#previewDialog"),
  previewTitle: document.querySelector("#previewTitle"),
  previewBody: document.querySelector("#previewBody"),
  openSourceLink: document.querySelector("#openSourceLink"),
  closePreviewButton: document.querySelector("#closePreviewButton"),
  toast: document.querySelector("#toast"),
  scanProgress: document.querySelector("#scanProgress"),
  historyRecords: document.querySelector("#historyRecords"),
};

async function api(url, options = {}) {
  const response = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!response.ok) {
    let message = `请求失败 (${response.status})`;
    try { message = (await response.json()).detail || message; } catch (_) {}
    throw new Error(message);
  }
  return response.status === 204 ? null : response.json();
}

function money(cents) {
  if (cents === null || cents === undefined) return "—";
  return new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" }).format(cents / 100);
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;",
  })[char]);
}

function showToast(message, error = false) {
  elements.toast.textContent = message;
  elements.toast.classList.toggle("error", error);
  elements.toast.classList.add("visible");
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => elements.toast.classList.remove("visible"), 2800);
}

async function loadPeople() {
  const { people } = await api("/api/people");
  elements.personSelect.innerHTML = people.map((person) => `<option>${escapeHtml(person)}</option>`).join("");
  state.person = people[0] || "";
  if (state.person) await loadReview();
}

async function loadReview() {
  state.data = await api(`/api/review/${encodeURIComponent(state.person)}`);
  const { records } = await api(`/api/history/${encodeURIComponent(state.person)}`);
  state.history = records;
  state.selectedOrders.clear();
  state.selectedInvoices.clear();
  render();
}

function showScanProgress(job) {
  state.scanJob = job;
  if (!job) {
    elements.scanProgress.hidden = true;
    elements.scanProgress.innerHTML = "";
    elements.scanButton.disabled = false;
    return;
  }
  const active = job.status === "queued" || job.status === "running";
  const total = Number(job.total || 0);
  const completed = Number(job.completed || 0);
  const progress = total ? `${completed} / ${total}` : "准备中";
  const errors = job.errors?.length ? `<small>有 ${job.errors.length} 个文件待复核</small>` : "";
  elements.scanProgress.hidden = false;
  elements.scanProgress.classList.toggle("scan-progress-error", job.status === "failed");
  elements.scanProgress.innerHTML = `<strong>${escapeHtml(job.message || "正在处理")}</strong><span>${progress}</span>${errors}`;
  elements.scanButton.disabled = false;
  if (active) elements.scanButton.textContent = job.cancel_requested ? "终止中…" : `终止识别 ${progress}`;
  else elements.scanButton.textContent = "识别未分类文件";
}

async function refreshScanStatus() {
  if (!state.person) return;
  const { job } = await api(`/api/batches/scan/${encodeURIComponent(state.person)}/status`);
  showScanProgress(job);
  if (!job || !["completed", "failed", "cancelled"].includes(job.status)) return;
  clearInterval(state.scanPollTimer);
  state.scanPollTimer = null;
  if (job.status === "failed") {
    showToast(`识别失败：${job.message}`, true);
    return;
  }
  if (job.status === "cancelled") {
    showToast("识别已终止，未生成不完整审核批次");
    return;
  }
  if (state.completedScanJob === job.id) return;
  state.completedScanJob = job.id;
  const result = job.result || {};
  showToast(`识别完成：${result.orders || 0} 笔订单、${result.invoices || 0} 张发票、${result.matches || 0} 组匹配`);
  await loadReview();
}

function startScanPolling() {
  clearInterval(state.scanPollTimer);
  refreshScanStatus().catch((error) => showToast(error.message, true));
  state.scanPollTimer = setInterval(() => {
    refreshScanStatus().catch((error) => showToast(error.message, true));
  }, 1500);
}

function render() {
  renderHistory();
  renderSummary();
  renderCategories();
  renderMatches();
  renderPending();
  updateSelectionBar();
  elements.confirmBatchButton.disabled = !state.data.batch || state.data.batch.status !== "review";
}

function renderHistory() {
  if (!state.history.length) {
    elements.historyRecords.innerHTML = '<div class="empty-state">暂无完成的批次</div>';
    return;
  }
  elements.historyRecords.innerHTML = state.history.map((record) => `
    <article class="history-record">
      <div><strong>${escapeHtml(record.completed_at)}</strong><span>批次 #${record.batch_id}</span></div>
      <span>已归档 ${record.summary.moved_files || 0} 个文件</span>
      <span>保留未匹配 ${record.summary.unmatched_files_kept || 0} 个文件</span>
      <a class="button button-small button-secondary" href="${record.report_url}">下载核对完成表</a>
    </article>`).join("");
}

function renderSummary() {
  const summary = state.data.summary;
  const cards = [
    ["逻辑订单", summary.orders],
    ["发票", summary.invoices],
    ["匹配组", summary.matched_groups],
    ["未匹配订单", summary.unmatched_orders],
    ["未匹配发票", summary.unmatched_invoices],
    ["待人工确认", summary.needs_review],
  ];
  elements.summary.innerHTML = cards.map(([label, value]) => `
    <article class="summary-card"><span>${label}</span><strong>${value}</strong></article>
  `).join("");
}

function renderCategories() {
  elements.bulkCategory.innerHTML = state.data.categories.map((value) => `<option>${value}</option>`).join("");
}

function categoryOptions(selected) {
  return state.data.categories.map((value) => `<option ${value === selected ? "selected" : ""}>${value}</option>`).join("");
}

function renderMatches() {
  if (!state.data.matches.length) {
    elements.matches.innerHTML = '<div class="empty-state">暂时没有匹配结果</div>';
    return;
  }
  elements.matches.innerHTML = state.data.matches.map((group) => {
    const hasDifference = group.difference_cents !== 0;
    const needsReview = group.status !== "confirmed" || hasDifference;
    return `
      <article class="match-card ${needsReview ? "needs-review" : ""} ${hasDifference ? "has-difference" : ""}" data-match-id="${group.id}">
        <div class="match-meta">
          <div class="chips">
            <span class="chip">${group.method === "auto" ? "AI自动匹配" : "人工匹配"}</span>
            <span class="chip ${hasDifference ? "chip-red" : "chip-green"}">差额 ${money(group.difference_cents)}</span>
            <span class="chip ${group.status === "confirmed" ? "chip-green" : "chip-amber"}">${group.status === "confirmed" ? "已确认" : "待确认"}</span>
          </div>
          <span>匹配组 #${group.id}</span>
        </div>
        <div class="match-content">
          <div class="match-side">${group.orders.map((item) => orderCard(item, false)).join("")}</div>
          <div class="match-arrow">⇄</div>
          <div class="match-side">${group.invoices.map((item) => invoiceCard(item, false)).join("")}</div>
          <div class="match-controls">
            <label>确认报销类型
              <select data-field="category">${categoryOptions(group.category)}</select>
            </label>
            <label>人工关联/审核说明
              <textarea data-field="reason" placeholder="特殊匹配必须填写原因">${escapeHtml(group.reason)}</textarea>
            </label>
            <div class="control-actions">
              <button class="button button-small button-primary" data-action="confirm-match">保存并确认</button>
              <button class="button button-small button-ghost" data-action="save-match">仅保存</button>
              <button class="button button-small button-danger" data-action="delete-match">取消匹配</button>
            </div>
          </div>
        </div>
      </article>`;
  }).join("");
}

function orderCard(item, selectable) {
  const selected = state.selectedOrders.has(item.id);
  return `
    <article class="document-card ${selected ? "selected" : ""}" draggable="true" data-kind="order" data-id="${item.id}" data-category="${escapeHtml(item.confirmed_category || item.category_suggestion)}">
      ${selectable ? `<input class="select-box" type="checkbox" data-select="order" data-id="${item.id}" ${selected ? "checked" : ""} aria-label="选择订单">` : ""}
      <div class="document-media" data-preview-url="${item.document.preview_url}" data-preview-name="${escapeHtml(item.document.original_name)}" data-preview-type="${item.document.mime_type}">
        <img src="${item.document.preview_url}" alt="${escapeHtml(item.item_name)}" loading="lazy">
      </div>
      <div class="document-info">
        <h4>${escapeHtml(item.item_name)}</h4>
        <dl>
          <dt>核对金额</dt><dd class="amount-editor"><input data-amount-input type="number" min="0.01" step="0.01" value="${(item.match_cents / 100).toFixed(2)}"><button class="button button-small button-ghost" data-action="save-order-amount">保存</button></dd>
          <dt>原实付</dt><dd>${money(item.paid_cents)}</dd>
          ${item.refund_cents ? `<dt>退款</dt><dd>${money(item.refund_cents)}</dd>` : ""}
          <dt>AI建议</dt><dd>${escapeHtml(item.category_suggestion)}</dd>
          <dt>文件</dt><dd>${escapeHtml(item.document.original_name)}${item.item_index > 1 ? ` · 第${item.item_index}笔` : ""}</dd>
          ${item.extraction_note ? `<dt>提示</dt><dd>${escapeHtml(item.extraction_note)}</dd>` : ""}
        </dl>
        <button class="delete-document-link" data-action="delete-document">从 Web 删除</button>
        ${selectable ? pendingReviewControls("order", item) : ""}
      </div>
    </article>`;
}

function invoiceCard(item, selectable) {
  const selected = state.selectedInvoices.has(item.id);
  return `
    <article class="document-card ${selected ? "selected" : ""}" draggable="true" data-kind="invoice" data-id="${item.id}" data-category="${escapeHtml(item.confirmed_category || item.category_suggestion)}">
      ${selectable ? `<input class="select-box" type="checkbox" data-select="invoice" data-id="${item.id}" ${selected ? "checked" : ""} aria-label="选择发票">` : ""}
      <div class="document-media pdf-media" data-preview-url="${item.document.preview_url}" data-preview-name="${escapeHtml(item.document.original_name)}" data-preview-type="${item.document.mime_type}">
        <strong>PDF</strong><span>点击预览</span>
      </div>
      <div class="document-info">
        <h4>${escapeHtml(item.item_name)}</h4>
        <dl>
          <dt>价税合计</dt><dd class="amount-editor"><input data-amount-input type="number" min="0.01" step="0.01" value="${(item.total_cents / 100).toFixed(2)}"><button class="button button-small button-ghost" data-action="save-invoice-amount">保存</button></dd>
          <dt>开票日期</dt><dd>${escapeHtml(item.issue_date || "—")}</dd>
          <dt>发票号码</dt><dd>No.${escapeHtml(item.invoice_number)}</dd>
          <dt>AI建议</dt><dd>${escapeHtml(item.category_suggestion)}</dd>
          ${item.extraction_note ? `<dt>提示</dt><dd>${escapeHtml(item.extraction_note)}</dd>` : ""}
        </dl>
        <a class="source-link" href="${item.document.preview_url}" target="_blank" rel="noopener">打开源 PDF ↗</a>
        <button class="delete-document-link" data-action="delete-document">从 Web 删除</button>
        ${selectable ? pendingReviewControls("invoice", item) : ""}
      </div>
    </article>`;
}

function pendingReviewControls(kind, item) {
  const selected = item.confirmed_category || item.category_suggestion;
  const reviewed = item.review_status === "confirmed";
  return `
    <div class="pending-review-controls">
      <select data-pending-category aria-label="确认报销类型">${categoryOptions(selected)}</select>
      <button class="button button-small ${reviewed ? "button-ghost" : "button-primary"}" data-action="review-${kind}">
        ${reviewed ? "重新确认" : "确认分类"}
      </button>
      ${reviewed ? '<span class="reviewed-label">已确认</span>' : ""}
    </div>`;
}

function renderPending() {
  elements.orderCount.textContent = state.data.unmatched_orders.length;
  elements.invoiceCount.textContent = state.data.unmatched_invoices.length;
  elements.pendingOrders.innerHTML = state.data.unmatched_orders.length
    ? state.data.unmatched_orders.map((item) => orderCard(item, true)).join("")
    : '<div class="empty-state">所有订单均已建立匹配</div>';
  elements.pendingInvoices.innerHTML = state.data.unmatched_invoices.length
    ? state.data.unmatched_invoices.map((item) => invoiceCard(item, true)).join("")
    : '<div class="empty-state">所有发票均已建立匹配</div>';
}

function updateSelectionBar() {
  elements.selectionSummary.textContent = `已选 ${state.selectedOrders.size} 条订单、${state.selectedInvoices.size} 张发票`;
  elements.bulkMatchButton.disabled = !(state.selectedOrders.size && state.selectedInvoices.size);
}

async function createMatch(orderIds, invoiceIds, category, reason = "人工拖拽匹配") {
  await api("/api/matches", {
    method: "POST",
    body: JSON.stringify({ person: state.person, order_ids: orderIds, invoice_ids: invoiceIds, category, reason }),
  });
  showToast("已建立人工匹配，请继续确认分类和说明");
  await loadReview();
}

function findItem(kind, id) {
  const items = kind === "order" ? state.data.unmatched_orders : state.data.unmatched_invoices;
  return items.find((item) => item.id === Number(id));
}

async function handleDrop(targetKind, targetId, payload, targetGroupId = null) {
  if (!payload) return;
  if (targetGroupId) {
    await api(`/api/matches/${targetGroupId}/items`, {
      method: "POST",
      body: JSON.stringify({ kind: payload.kind, item_id: Number(payload.id) }),
    });
    showToast("已加入匹配组，金额差额已重新计算");
    await loadReview();
    return;
  }
  if (payload.kind === targetKind) return;
  const orderId = targetKind === "order" ? Number(targetId) : Number(payload.id);
  const invoiceId = targetKind === "invoice" ? Number(targetId) : Number(payload.id);
  const order = findItem("order", orderId);
  const invoice = findItem("invoice", invoiceId);
  const category = order?.category_suggestion || invoice?.category_suggestion || "其他";
  await createMatch([orderId], [invoiceId], category);
}

function openPreview(url, name, mimeType) {
  elements.previewTitle.textContent = name;
  elements.openSourceLink.href = url;
  elements.previewBody.innerHTML = mimeType === "application/pdf"
    ? `<iframe src="${url}" title="${escapeHtml(name)}"></iframe>`
    : `<img src="${url}" alt="${escapeHtml(name)}">`;
  elements.previewDialog.showModal();
}

document.addEventListener("click", async (event) => {
  const preview = event.target.closest("[data-preview-url]");
  if (preview) {
    openPreview(preview.dataset.previewUrl, preview.dataset.previewName, preview.dataset.previewType);
    return;
  }

  const actionButton = event.target.closest("[data-action]");
  if (!actionButton) return;
  if (actionButton.dataset.action === "review-order" || actionButton.dataset.action === "review-invoice") {
    const card = actionButton.closest(".document-card");
    const kind = actionButton.dataset.action === "review-order" ? "orders" : "invoices";
    const category = card.querySelector("[data-pending-category]").value;
    try {
      await api(`/api/${kind}/${card.dataset.id}`, {
        method: "PATCH",
        body: JSON.stringify({ category, status: "confirmed" }),
      });
      showToast("分类已确认");
      await loadReview();
    } catch (error) { showToast(error.message, true); }
    return;
  }
  if (actionButton.dataset.action === "delete-document") {
    const card = actionButton.closest(".document-card");
    try {
      const itemId = Number(card.dataset.id);
      const kind = card.dataset.kind === "order" ? "orders" : "invoices";
      const items = kind === "orders"
        ? [...state.data.unmatched_orders, ...state.data.matches.flatMap((group) => group.orders)]
        : [...state.data.unmatched_invoices, ...state.data.matches.flatMap((group) => group.invoices)];
      const item = items.find((value) => value.id === itemId);
      if (!item) throw new Error("未找到文件记录");
      await api(`/api/documents/${item.document.id}`, { method: "DELETE" });
      showToast("已从 Web 删除；点击「刷新识别结果」可恢复该文件");
      await loadReview();
    } catch (error) { showToast(error.message, true); }
    return;
  }
  if (actionButton.dataset.action === "save-order-amount" || actionButton.dataset.action === "save-invoice-amount") {
    const card = actionButton.closest(".document-card");
    const kind = actionButton.dataset.action === "save-order-amount" ? "orders" : "invoices";
    const amount = Math.round(Number(card.querySelector("[data-amount-input]").value) * 100);
    if (!Number.isSafeInteger(amount) || amount <= 0) {
      showToast("请输入大于 0 的金额", true);
      return;
    }
    try {
      await api(`/api/${kind}/${card.dataset.id}`, {
        method: "PATCH",
        body: JSON.stringify({ category: card.dataset.category || "其他", status: "confirmed", amount_cents: amount }),
      });
      showToast("核对金额已保存，匹配差额已更新");
      await loadReview();
    } catch (error) { showToast(error.message, true); }
    return;
  }
  const matchCard = actionButton.closest("[data-match-id]");
  const groupId = Number(matchCard.dataset.matchId);
  try {
    if (actionButton.dataset.action === "delete-match") {
      if (!confirm("取消该匹配并将订单、发票放回待匹配区域？")) return;
      await api(`/api/matches/${groupId}`, { method: "DELETE" });
      showToast("匹配已取消");
    } else {
      const category = matchCard.querySelector('[data-field="category"]').value;
      const reason = matchCard.querySelector('[data-field="reason"]').value;
      const status = actionButton.dataset.action === "confirm-match" ? "confirmed" : "suggested";
      await api(`/api/matches/${groupId}`, {
        method: "PATCH",
        body: JSON.stringify({ category, reason, status }),
      });
      showToast(status === "confirmed" ? "匹配已确认" : "审核内容已保存");
    }
    await loadReview();
  } catch (error) { showToast(error.message, true); }
});

document.addEventListener("change", (event) => {
  const checkbox = event.target.closest("[data-select]");
  if (!checkbox) return;
  const collection = checkbox.dataset.select === "order" ? state.selectedOrders : state.selectedInvoices;
  const id = Number(checkbox.dataset.id);
  checkbox.checked ? collection.add(id) : collection.delete(id);
  checkbox.closest(".document-card").classList.toggle("selected", checkbox.checked);
  updateSelectionBar();
});

document.addEventListener("dragstart", (event) => {
  const card = event.target.closest('.document-card[draggable="true"]');
  if (!card) return;
  event.dataTransfer.effectAllowed = "link";
  event.dataTransfer.setData("application/json", JSON.stringify({ kind: card.dataset.kind, id: Number(card.dataset.id) }));
});

document.addEventListener("dragover", (event) => {
  const matchCard = event.target.closest("[data-match-id]");
  const card = event.target.closest('.document-card[draggable="true"]');
  if (!matchCard && !card) return;
  event.preventDefault();
  (matchCard || card).classList.add("drag-over");
});

document.addEventListener("dragleave", (event) => {
  event.target.closest(".document-card, [data-match-id]")?.classList.remove("drag-over");
});

document.addEventListener("drop", async (event) => {
  const matchCard = event.target.closest("[data-match-id]");
  const card = event.target.closest('.document-card[draggable="true"]');
  if (!matchCard && !card) return;
  event.preventDefault();
  (matchCard || card).classList.remove("drag-over");
  try {
    const payload = JSON.parse(event.dataTransfer.getData("application/json"));
    await handleDrop(card?.dataset.kind, card?.dataset.id, payload, matchCard?.dataset.matchId);
  } catch (error) { showToast(error.message || "拖拽匹配失败", true); }
});

elements.personSelect.addEventListener("change", async () => {
  state.person = elements.personSelect.value;
  try {
    await loadReview();
    startScanPolling();
  } catch (error) { showToast(error.message, true); }
});
elements.scanButton.addEventListener("click", async () => {
  if (!state.person) return;
  if (["queued", "running"].includes(state.scanJob?.status)) {
    const result = await api(`/api/batches/scan/${encodeURIComponent(state.person)}/cancel`, { method: "POST" });
    showScanProgress(result.job);
    showToast("已请求终止：当前文件完成后将停止");
    return;
  }
  elements.scanButton.disabled = true;
  elements.scanButton.textContent = "正在创建任务…";
  try {
    const result = await api(`/api/batches/scan/${encodeURIComponent(state.person)}`, { method: "POST" });
    showScanProgress(result.job);
    showToast(result.started ? "识别任务已开始，可继续浏览页面" : "该人员已有识别任务在运行中");
    startScanPolling();
  } catch (error) {
    showToast(error.message, true);
    elements.scanButton.disabled = false;
    elements.scanButton.textContent = "识别未分类文件";
  }
});
elements.clearResultsButton.addEventListener("click", async () => {
  if (!state.person) return;
  const originalText = elements.clearResultsButton.textContent;
  elements.clearResultsButton.disabled = true;
  elements.clearResultsButton.textContent = "正在清除…";
  showToast(`正在清除 ${state.person} 的识别结果…`);
  try {
    const result = await api(`/api/review/${encodeURIComponent(state.person)}`, { method: "DELETE" });
    showToast(`已清除 ${result.removed_batches} 个批次；原始文件未删除，点击"刷新识别结果"可重新识别恢复`);
    await loadReview();
  } catch (error) {
    showToast(error.message, true);
  } finally {
    elements.clearResultsButton.disabled = false;
    elements.clearResultsButton.textContent = originalText;
  }
});
elements.refreshButton.addEventListener("click", async () => {
  if (!state.person) return;
  // 已有审核批次：先恢复被“从 Web 删除”的文件，再重新加载；没有批次：重新识别未分类文件。
  if (state.data?.batch) {
    try {
      const result = await api(`/api/review/${encodeURIComponent(state.person)}/restore`, { method: "POST" });
      await loadReview();
      showToast(result.restored > 0 ? `已恢复 ${result.restored} 个从 Web 删除的文件` : "已重新加载当前识别结果");
    } catch (error) {
      showToast(error.message, true);
    }
    return;
  }
  if (["queued", "running"].includes(state.scanJob?.status)) {
    showToast("已有识别任务在运行中，请稍候");
    return;
  }
  try {
    const result = await api(`/api/batches/scan/${encodeURIComponent(state.person)}`, { method: "POST" });
    showScanProgress(result.job);
    showToast(result.started ? "已重新识别未分类文件，正在生成审核结果…" : "该人员已有识别任务在运行中");
    startScanPolling();
  } catch (error) {
    showToast(error.message, true);
  }
});
elements.clearSelectionButton.addEventListener("click", () => {
  state.selectedOrders.clear();
  state.selectedInvoices.clear();
  renderPending();
  updateSelectionBar();
});
elements.bulkMatchButton.addEventListener("click", async () => {
  try {
    await createMatch(
      [...state.selectedOrders],
      [...state.selectedInvoices],
      elements.bulkCategory.value,
      "人工组合匹配",
    );
  } catch (error) { showToast(error.message, true); }
});
elements.confirmBatchButton.addEventListener("click", async () => {
  const originalText = elements.confirmBatchButton.textContent;
  elements.confirmBatchButton.disabled = true;
  elements.confirmBatchButton.textContent = "正在归档…";
  try {
    const result = await api(`/api/batches/${state.data.batch.id}/confirm`, { method: "POST", body: JSON.stringify({ dry_run: false }) });
    showToast(`归档完成：已移动 ${result.moved_files} 个文件，核对完成表已生成`);
    await loadReview();
  } catch (error) { showToast(error.message, true); }
  finally {
    elements.confirmBatchButton.textContent = originalText;
    elements.confirmBatchButton.disabled = !state.data.batch || state.data.batch.status !== "review";
  }
});
elements.closePreviewButton.addEventListener("click", () => elements.previewDialog.close());
elements.previewDialog.addEventListener("close", () => { elements.previewBody.innerHTML = ""; });

loadPeople().then(startScanPolling).catch((error) => showToast(error.message, true));
