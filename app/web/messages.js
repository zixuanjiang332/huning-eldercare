import { API_ROOT, WORKBENCH, MAX_REPLY_LENGTH, WELCOME_REPLY, elements, state, ApiError, request, setLiveStatus, formatTime, memoryErrorMessage } from "./core.js";

let followMessages = true;

function updateScrollPosition() {
  followMessages = elements.messages.scrollHeight - elements.messages.clientHeight - elements.messages.scrollTop < 80;
  elements.latestMessageButton.hidden = followMessages;
}

function removeEmptyState() {
  const emptyState = document.getElementById("emptyState");
  if (emptyState) {
    emptyState.remove();
  }
}

export function updateSpeechButtons() {
  const supported = "speechSynthesis" in window && "SpeechSynthesisUtterance" in window;
  elements.speechControls.hidden = !supported || !state.lastReply;
  elements.speakButton.hidden = state.speaking;
  elements.stopSpeakButton.hidden = !state.speaking;
  elements.speakButton.disabled = !supported || !state.lastReply;
  elements.stopSpeakButton.disabled = !supported;
}

export function restoreEmptyState() {
  elements.messages.replaceChildren();
  state.speaking = false;
  const welcome = renderMessage("assistant", WELCOME_REPLY, { transient: true });
  welcome.id = "emptyState";
  scrollMessagesToEnd(true);
}

export function scrollMessagesToEnd(force = false) {
  if (force) followMessages = true;
  if (followMessages) elements.messages.scrollTo({ top: elements.messages.scrollHeight, behavior: "instant" });
  elements.latestMessageButton.hidden = followMessages;
}

function normalizeSources(sources) {
  if (!Array.isArray(sources)) {
    return [];
  }
  return sources.filter((source) => source && typeof source === "object");
}

function safeSourceUrl(value) {
  if (typeof value !== "string" || !value.trim()) {
    return null;
  }
  try {
    const parsed = new URL(value);
    return parsed.protocol === "http:" || parsed.protocol === "https:"
      ? parsed.href
      : null;
  } catch (_error) {
    return null;
  }
}

export function appendSources(card, sources) {
  const normalized = normalizeSources(sources);
  if (!normalized.length) {
    return;
  }

  const section = document.createElement("details");
  section.className = "source-section";
  const summary = document.createElement("summary");
  summary.textContent = "查看参考资料";
  const list = document.createElement("div");
  list.className = "source-list";

  normalized.forEach((source) => {
    const sourceCard = document.createElement("div");
    sourceCard.className = "source-card";
    const sourceTitle = String(
      source.source_title || source.title || source.card_id || "参考资料",
    );
    const safeUrl = safeSourceUrl(source.source_url);
    const title = document.createElement(safeUrl ? "a" : "strong");
    title.textContent = sourceTitle;
    if (safeUrl) {
      title.href = safeUrl;
      title.target = "_blank";
      title.rel = "noopener noreferrer";
    }
    const origin = document.createElement("span");
    origin.textContent = source.source_org ? String(source.source_org) : "来源机构未标注";
    sourceCard.append(title, origin);
    list.append(sourceCard);
  });

  section.append(summary, list);
  card.append(section);
}

function normalizeMemoryUpdates(updates) {
  if (!Array.isArray(updates)) {
    return [];
  }
  return updates.filter((update) => (
    update
    && typeof update === "object"
    && typeof update.memory_id === "string"
    && typeof (update.content || update.text) === "string"
  ));
}

export function appendMemoryUpdates(card, updates, seen = new Set()) {
  normalizeMemoryUpdates(updates).forEach((update) => {
    const memoryId = update.memory_id;
    if (seen.has(memoryId)) {
      return;
    }
    seen.add(memoryId);

    let list = card.querySelector(".memory-updates");
    if (!list) {
      list = document.createElement("div");
      list.className = "memory-updates";
      list.setAttribute("aria-label", "本次更新的长期记忆");
      const speechControls = elements.speechControls.parentElement === card
        ? elements.speechControls
        : null;
      card.insertBefore(list, speechControls);
    }

    const row = document.createElement("div");
    row.className = "memory-update";
    const label = document.createElement("span");
    label.textContent = `${update.status === "pending" ? "待您确认" : "已记住"}：${String(update.content || update.text)}`;
    const undoButton = document.createElement("button");
    undoButton.type = "button";
    undoButton.textContent = "撤销";
    undoButton.addEventListener("click", async () => {
      const epoch = state.authEpoch;
      if (!Number.isInteger(update.version)) {
        setLiveStatus("请在“记忆与画像”中查看这条记忆的最新内容后再删除。", true);
        elements.memoryButton.click();
        return;
      }
      if (!window.confirm("从记忆和画像中移除这条内容？小宁不再使用相关旧内容，其他记忆和聊天原文仍保留。")) {
        return;
      }
      undoButton.disabled = true;
      try {
        await request(`${API_ROOT}/memories/${encodeURIComponent(memoryId)}?expected_version=${update.version}`, {
          method: "DELETE",
        });
        row.remove();
        if (!list.childElementCount) {
          list.remove();
        }
        setLiveStatus("已撤销这条长期记忆。");
      } catch (error) {
        if (WORKBENCH && epoch !== state.authEpoch) return;
        undoButton.disabled = false;
        setLiveStatus(memoryErrorMessage(error), true);
      }
    });
    row.append(label, undoButton);
    list.append(row);
  });
}

export function renderMessage(role, text, metadata = {}) {
  removeEmptyState();
  const wrapper = document.getElementById("messageTemplate").content.firstElementChild.cloneNode(true);
  wrapper.className = `message ${role}`;
  if (metadata.streaming) wrapper.classList.add("streaming");
  if (metadata.route === "safety") wrapper.classList.add("safety");
  if (metadata.error) wrapper.classList.add("error");

  const card = wrapper.querySelector(".message-card");
  wrapper.querySelector(".message-text").textContent = text;
  if (role === "assistant" && !metadata.streaming) {
    appendSources(card, metadata.sources);
    appendMemoryUpdates(card, metadata.memoryUpdates);
    if (!metadata.historical) {
      state.lastReply = text;
      state.speaking = false;
      card.append(elements.speechControls);
      updateSpeechButtons();
    }
  }

  const time = wrapper.querySelector(".message-time");
  if (!metadata.transient) {
    const readableTime = formatTime(metadata.createdAt);
    if (readableTime) {
      time.hidden = false;
      time.textContent = readableTime;
      if (metadata.createdAt) time.dateTime = String(metadata.createdAt);
    }
  }
  elements.messages.append(wrapper);
  scrollMessagesToEnd();
  return wrapper;
}

export function createStreamingReply(createdAt) {
  const wrapper = renderMessage("assistant", "", {
    createdAt,
    streaming: true,
  });
  return {
    wrapper,
    card: wrapper.querySelector(".message-card"),
    messageText: wrapper.querySelector(".message-text"),
    seenMemories: new Set(),
  };
}

export function setStreamingRoute(stream, route) {
  if (route === "safety") {
    stream.wrapper.classList.add("safety");
  }
}

export function completeStreamingReply(stream, response) {
  const reply = response && typeof response.reply === "string"
    ? response.reply.trim()
    : "";
  if (!reply || reply.length > MAX_REPLY_LENGTH) {
    throw new ApiError(502, "暂时没有收到完整回答，请再试一次。");
  }
  stream.messageText.textContent = reply;
  stream.wrapper.classList.remove("streaming");
  setStreamingRoute(stream, response.route);
  if (!stream.card.querySelector(".source-section")) {
    appendSources(stream.card, response.sources);
  }
  appendMemoryUpdates(stream.card, response.memory_updates, stream.seenMemories);
  state.lastReply = reply;
  state.speaking = false;
  stream.card.append(elements.speechControls);
  updateSpeechButtons();
  scrollMessagesToEnd();
}

export function attachDigitalAction(card, text, onClick) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "secondary-button digital-action";
  button.textContent = text;
  button.addEventListener("click", onClick);
  card.append(button);
}

export function renderTurn(turn, { historical = false, onEdit, onRefresh } = {}) {
  if (!turn || typeof turn !== "object") {
    return;
  }
  const userText = turn.user_text || turn.message;
  const assistantText = turn.assistant_text || turn.reply;
  if (typeof userText === "string" && userText) {
    renderMessage("user", userText, { createdAt: turn.created_at });
  }
  if (turn.status === "pending") {
    const pending = renderMessage("status", "这条消息已保存，回复尚未完成。", { transient: true });
    if (turn.trace?.includes("digital_help") && onRefresh) attachDigitalAction(pending, "查看最新状态", onRefresh);
    return;
  }
  if (typeof assistantText === "string" && assistantText) {
    const wrapper = renderMessage("assistant", assistantText, {
      historical,
      route: turn.route,
      sources: turn.sources,
      memoryUpdates: turn.memory_updates,
      createdAt: turn.created_at,
    });
    if (turn.trace?.includes("digital_help") && onEdit) {
      attachDigitalAction(wrapper.querySelector(".message-card"), turn.status === "failed" ? "重新填写或重试" : "修改问题再问", () => onEdit(turn));
    }
  }
}

export function initializeMessages() {
  elements.messages.addEventListener("scroll", updateScrollPosition, { passive: true });
  elements.latestMessageButton.addEventListener("click", () => {
    scrollMessagesToEnd(true);
    elements.messageInput.focus({ preventScroll: true });
  });
  elements.speakButton.addEventListener("click", () => {
    if (!state.lastReply || !("speechSynthesis" in window)) {
      return;
    }
    window.speechSynthesis.cancel();
    const epoch = state.authEpoch;
    const utterance = new SpeechSynthesisUtterance(state.lastReply);
    utterance.lang = "zh-CN";
    utterance.rate = 0.9;
    utterance.pitch = 1;
    utterance.addEventListener("start", () => {
      if (WORKBENCH && epoch !== state.authEpoch) return;
      state.speaking = true;
      updateSpeechButtons();
      setLiveStatus("正在朗读小宁的回答…");
    });
    utterance.addEventListener("end", () => {
      if (WORKBENCH && epoch !== state.authEpoch) return;
      state.speaking = false;
      updateSpeechButtons();
      setLiveStatus("朗读已完成。");
    });
    utterance.addEventListener("error", () => {
      if (WORKBENCH && epoch !== state.authEpoch) return;
      state.speaking = false;
      updateSpeechButtons();
      setLiveStatus("朗读失败，请检查浏览器声音设置。", true);
    });
    window.speechSynthesis.speak(utterance);
  });
  
  elements.stopSpeakButton.addEventListener("click", () => {
    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
      state.speaking = false;
      updateSpeechButtons();
      setLiveStatus("已停止朗读。");
    }
  });
}
