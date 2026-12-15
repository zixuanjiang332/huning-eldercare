import { API_ROOT, WORKBENCH, MEMORY_CATEGORIES, EVENTS, elements, state, request, memoryErrorMessage, textElement, formatHistoryTime, closeConversationMenu, hasAccess } from "./core.js";

function fillCategories(select, value = "note") {
  const selected = value in MEMORY_CATEGORIES ? value : "note";
  Object.entries(MEMORY_CATEGORIES).forEach(([key, label]) => {
    const option = textElement("option", label);
    option.value = key;
    option.defaultSelected = key === selected;
    select.append(option);
  });
  select.value = selected;
}

function localDateTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  date.setMinutes(date.getMinutes() - date.getTimezoneOffset());
  return date.toISOString().slice(0, 16);
}

function eventTime(input) {
  return input.value ? new Date(input.value).toISOString() : null;
}

function memoryCard(memory) {
  const item = document.getElementById("memoryCardTemplate").content.firstElementChild.cloneNode(true);
  item.dataset.memoryId = memory.memory_id;
  item.dataset.category = memory.category;
  item.dataset.updatedAt = memory.updated_at;
  item.querySelector(".memory-category").textContent = MEMORY_CATEGORIES[memory.category] || "其他";
  item.querySelector(".memory-content").textContent = memory.content;
  const meta = [
    memory.event_at ? "发生 " + formatHistoryTime(memory.event_at) : "",
    "更新 " + formatHistoryTime(memory.updated_at),
  ];
  item.querySelector(".management-item-meta").textContent = meta.filter(Boolean).join(" · ");
  const editButton = textElement("button", "修改", "secondary-button memory-edit");
  editButton.type = "button";
  const form = document.createElement("form");
  form.className = "memory-form";
  form.hidden = true;
  const contentLabel = textElement("label", "记忆内容");
  const input = document.createElement("textarea");
  input.rows = 3;
  input.required = true;
  input.maxLength = 512;
  input.value = memory.content;
  contentLabel.append(input);
  const fields = textElement("div", "", "memory-fields");
  const categoryLabel = textElement("label", "分类");
  const select = document.createElement("select");
  fillCategories(select, memory.category);
  categoryLabel.append(select);
  const timeLabel = textElement("label", "事件时间");
  const time = document.createElement("input");
  time.type = "datetime-local";
  time.value = localDateTime(memory.event_at);
  timeLabel.append(time);
  fields.append(categoryLabel, timeLabel);
  const actions = textElement("div", "", "memory-form-actions");
  const cancel = textElement("button", "取消", "secondary-button");
  cancel.type = "button";
  const save = textElement("button", "保存");
  save.type = "submit";
  actions.append(cancel, save);
  const source = textElement("p", "", "management-item-meta memory-source");
  source.hidden = true;
  form.append(contentLabel, fields, source, actions);
  editButton.addEventListener("click", async () => {
    form.hidden = false;
    editButton.hidden = true;
    input.focus();
    try {
      const detail = await request(API_ROOT + "/memories/" + encodeURIComponent(memory.memory_id));
      if (!form.isConnected || form.hidden) return;
      const evidence = detail.document_evidence?.at(-1);
      if (evidence) {
        source.textContent = (evidence.historical ? "修改前资料：" : "来源：") + evidence.filename + " · "
          + (evidence.locations?.map(item => item.label).join("、") || "旧记录未保存位置");
        source.hidden = false;
      }
    } catch (error) {
      if (form.isConnected && !form.hidden) showMemoryError(error);
    }
  });
  cancel.addEventListener("click", () => {
    const replacement = memoryCard(memory);
    item.replaceWith(replacement);
    replacement.querySelector(".memory-edit").focus({ preventScroll: true });
    loadMemoryList({ quiet: true }).catch(showMemoryError);
    if (memory.status === "pending") {
      importSignature = "";
      loadImports().catch(showMemoryError);
    }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const content = input.value.trim();
    if (!content) { showMemoryError(new Error("请输入记忆内容，不能只填写空格。")); input.focus(); return; }
    const epoch = state.authEpoch;
    save.disabled = true;
    cancel.disabled = true;
    try {
      const saved = await request(API_ROOT + "/memories/" + encodeURIComponent(memory.memory_id), {
        method: "PATCH",
        body: JSON.stringify({ content, category: select.value, event_at: eventTime(time), expected_version: memory.version,
          ...(memory.status === "pending" ? { status: "active" } : {}) }),
      });
      const replacement = item.parentElement === elements.memoryList ? insertMemoryCard(saved, item) : memoryCard(saved);
      if (item.isConnected) item.replaceWith(replacement);
      replacement.querySelector(".memory-edit").focus({ preventScroll: true });
      await loadMemoryList({ quiet: true });
      if (WORKBENCH) await loadImports();
      elements.memoryDialogStatus.textContent = "已保存";
    } catch (error) {
      if (epoch === state.authEpoch) showMemoryError(error);
    } finally {
      if (epoch === state.authEpoch) { save.disabled = false; cancel.disabled = false; }
    }
  });
  item.append(editButton, form);
  return item;
}

function insertMemoryCard(memory, previous = null) {
  const categories = Object.keys(MEMORY_CATEGORIES);
  const before = Array.from(elements.memoryList.children).find(item => item !== previous && (
    categories.indexOf(item.dataset.category) > categories.indexOf(memory.category)
    || (item.dataset.category === memory.category && item.dataset.updatedAt < memory.updated_at)
  ));
  const card = memoryCard(memory);
  elements.memoryList.insertBefore(card, before || null);
  previous?.remove();
  return card;
}

function showMemoryError(error) {
  elements.memoryDialogStatus.textContent = memoryErrorMessage(error);
}

export function memoryPanelInUse() {
  return !elements.memoryAddForm.hidden
    || Boolean(elements.memoryList.querySelector("form:not([hidden])"))
    || Boolean(elements.importList.querySelector("form:not([hidden])"));
}

function profileVisible() {
  return !document.hidden && hasAccess()
    && (WORKBENCH ? state.adminAuthenticated && document.body.dataset.panel === "profile" : elements.memoryDialog.open);
}

export async function loadMemoryList({ quiet = false } = {}) {
  if (quiet && memoryPanelInUse()) return;
  const load = ++state.memoryLoad;
  const payload = await request(API_ROOT + "/profile");
  if (load !== state.memoryLoad || (quiet && memoryPanelInUse())) return;
  const memories = Object.keys(MEMORY_CATEGORIES).flatMap(category => (payload.groups?.[category] || [])
    .filter(memory => memory && typeof memory.memory_id === "string" && typeof memory.content === "string")
    .sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at))));
  const focusedId = elements.memoryList.contains(document.activeElement)
    ? document.activeElement.closest("[data-memory-id]")?.dataset.memoryId : null;
  elements.memoryList.replaceChildren(...memories.map(memoryCard));
  if (focusedId) {
    const card = Array.from(elements.memoryList.children).find(item => item.dataset.memoryId === focusedId);
    (card?.querySelector(".memory-edit") || elements.memoryAddToggle).focus({ preventScroll: true });
  }
  elements.memoryEmpty.hidden = memories.length > 0;
  state.memoryEpoch = payload.epoch;
  const expirations = memories.map(memory => Date.parse(memory.expires_at)).filter(Number.isFinite);
  state.memoryNextExpiry = expirations.length ? Math.min(...expirations) : null;
  if (!quiet) elements.memoryDialogStatus.textContent = "";
}

let importSignature = "";
let importBusy = false;
let refreshing = false;

async function loadImports() {
  const tasks = await request(API_ROOT + "/imports");
  if (elements.importList.querySelector("form:not([hidden])")) return;
  const signature = JSON.stringify(tasks);
  if (signature === importSignature) return;
  importSignature = signature;
  const nodes = (Array.isArray(tasks) ? tasks : []).map(task => {
    const row = textElement("div", "", "import-item");
    row.dataset.status = task.status;
    const copy = textElement("div", "", "import-copy");
    copy.append(textElement("strong", task.filename || "文档"));
    const labels = { queued: "等待导入", processing: "正在导入", completed: "已导入 " + (task.imported_count || 0) + " 条记忆", failed: "导入失败", paused: "已暂停", forgotten: "已移除" };
    const label = (labels[task.status] || "等待导入") + (task.conflict_count ? "，" + task.conflict_count + " 条待修改" : "");
    copy.append(textElement("span", label, "management-item-meta"));
    if (task.status === "failed" || task.status === "paused") {
      const errors = { quota_exhausted: "今日整理额度已用完", memory_changed: "资料已更新，请重新整理", interrupted: "整理已中断" };
      if (task.error) copy.append(textElement("span", errors[task.error] || "整理未完成，请重试", "import-error"));
      const retry = textElement("button", "重试", "secondary-button");
      retry.type = "button";
      retry.addEventListener("click", async () => {
        const epoch = state.authEpoch;
        retry.disabled = true;
        try {
          await request(API_ROOT + "/imports/" + encodeURIComponent(task.document_id) + "/retry", { method: "POST" });
          await loadImports();
        } catch (error) {
          if (epoch === state.authEpoch) {
            elements.importStatus.textContent = error.message;
            retry.disabled = false;
          }
        }
      });
      row.append(copy, retry);
    } else {
      row.append(copy);
      if (!["completed", "forgotten"].includes(task.status)) {
        const progress = document.createElement("progress");
        progress.setAttribute("aria-label", task.filename + "导入进度");
        progress.max = Math.max(1, task.chunk_count || 0);
        if (task.chunk_count > 0) progress.value = task.completed_chunks || 0;
        row.append(progress);
      }
    }
    if (task.conflict_count) {
      const edit = textElement("button", "修改", "secondary-button");
      edit.type = "button";
      edit.addEventListener("click", async () => {
        const epoch = state.authEpoch;
        edit.disabled = true;
        try {
          const detail = await request(API_ROOT + "/imports/" + encodeURIComponent(task.document_id));
          const conflicts = textElement("div", "", "import-conflicts");
          conflicts.append(...(detail.conflicts || []).map(memory => memoryCard({ ...memory, status: "pending", updated_at: memory.updated_at || task.updated_at })));
          row.append(conflicts);
          edit.remove();
        } catch (error) {
          if (epoch === state.authEpoch) { elements.importStatus.textContent = error.message; edit.disabled = false; }
        }
      });
      row.append(edit);
    }
    return row;
  });
  elements.importList.replaceChildren(...nodes);
}

export async function refreshProfile() {
  if (!profileVisible() || refreshing || state.memoryMutations) return;
  const epoch = state.authEpoch;
  refreshing = true;
  try {
    const [version, imports] = await Promise.allSettled([request(API_ROOT + "/memory-version"), WORKBENCH ? loadImports() : Promise.resolve()]);
    if (epoch !== state.authEpoch || !profileVisible()) return;
    if (imports.status === "rejected") elements.importStatus.textContent = imports.reason.message;
    if (version.status === "rejected") throw version.reason;
    if (state.memoryEpoch !== version.value.epoch || (state.memoryNextExpiry !== null && Date.now() >= state.memoryNextExpiry)) {
      await loadMemoryList({ quiet: true });
    }
  } catch (error) {
    if (epoch === state.authEpoch) showMemoryError(error);
  } finally { refreshing = false; }
}

export function initializeMemory(onOpenProfile) {
  fillCategories(elements.memoryAddCategory);
  // Document import belongs to the care workbench, not the elder's conversation controls.
  elements.importButton.hidden = !WORKBENCH;
  elements.memoryButton.addEventListener("click", async () => {
    closeConversationMenu();
    if (WORKBENCH) { onOpenProfile(); return; }
    elements.memoryDialog.showModal();
    try { await loadMemoryList(); } catch (error) { showMemoryError(error); }
  });
  elements.memoryAddToggle.addEventListener("click", () => {
    elements.memoryAddForm.hidden = false;
    elements.memoryAddToggle.setAttribute("aria-expanded", "true");
    elements.memoryAddContent.focus();
  });
  elements.memoryAddCancel.addEventListener("click", () => {
    elements.memoryAddForm.reset();
    elements.memoryAddForm.hidden = true;
    elements.memoryAddToggle.setAttribute("aria-expanded", "false");
    elements.memoryAddToggle.focus({ preventScroll: true });
    refreshProfile();
  });
  elements.memoryAddForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const content = elements.memoryAddContent.value.trim();
    if (!content) { showMemoryError(new Error("请输入记忆内容，不能只填写空格。")); elements.memoryAddContent.focus(); return; }
    const epoch = state.authEpoch;
    elements.memoryAddButton.disabled = true;
    elements.memoryAddCancel.disabled = true;
    try {
      const saved = await request(API_ROOT + "/memories", {
        method: "POST",
        body: JSON.stringify({ content, category: elements.memoryAddCategory.value, event_at: eventTime(elements.memoryAddEventAt) }),
      });
      elements.memoryAddForm.reset();
      elements.memoryAddForm.hidden = true;
      elements.memoryAddToggle.setAttribute("aria-expanded", "false");
      elements.memoryAddToggle.focus({ preventScroll: true });
      if (!Array.from(elements.memoryList.children).some(item => item.dataset.memoryId === saved.memory_id)) {
        insertMemoryCard(saved);
        elements.memoryEmpty.hidden = true;
      }
      await loadMemoryList({ quiet: true });
      elements.memoryDialogStatus.textContent = "已保存";
    } catch (error) {
      if (epoch === state.authEpoch) showMemoryError(error);
    } finally {
      if (epoch === state.authEpoch) {
        elements.memoryAddButton.disabled = false;
        elements.memoryAddCancel.disabled = false;
      }
    }
  });
  elements.memoryCloseButton.addEventListener("click", () => elements.memoryDialog.close());
  elements.importButton.addEventListener("click", () => elements.importFile.click());
  elements.importFile.addEventListener("change", async () => {
    const file = elements.importFile.files[0];
    if (!file || importBusy) return;
    const epoch = state.authEpoch;
    importBusy = true;
    elements.importButton.disabled = true;
    elements.importStatus.textContent = "正在上传…";
    try {
      await request(API_ROOT + "/imports", {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream", "X-File-Name": encodeURIComponent(file.name) },
        body: file,
      });
      elements.importStatus.textContent = "";
      await loadImports();
      await refreshProfile();
    } catch (error) {
      if (epoch === state.authEpoch) elements.importStatus.textContent = error.message || "上传失败，请重新选择文档。";
    } finally {
      if (epoch === state.authEpoch) {
        importBusy = false;
        elements.importButton.disabled = false;
        elements.importFile.value = "";
      }
    }
  });
  document.addEventListener(EVENTS.CONTEXT_REFRESH, refreshProfile);
  document.addEventListener("visibilitychange", refreshProfile);
  window.setInterval(refreshProfile, 5000);
  document.addEventListener(EVENTS.AUTH_ENDED, () => {
    state.memoryEpoch = null;
    state.memoryNextExpiry = null;
    elements.memoryList.replaceChildren();
    elements.memoryAddForm.reset();
    elements.memoryAddForm.hidden = true;
    elements.memoryAddToggle.setAttribute("aria-expanded", "false");
    elements.memoryAddButton.disabled = false;
    elements.memoryAddCancel.disabled = false;
    elements.memoryEmpty.hidden = true;
    elements.memoryDialogStatus.textContent = "";
    elements.importStatus.textContent = "";
    elements.importList.replaceChildren();
    elements.importFile.value = "";
    elements.importButton.disabled = false;
    importBusy = false;
    importSignature = "";
  });
}
