import { API_ROOT, WORKBENCH, MAX_MESSAGE_LENGTH, MAX_REPLY_LENGTH, EVENTS, elements, state, ApiError, isUuid, hasAccess, createTurnId, request, streamTurn, setBusy, setLiveStatus, showTokenDialog, closeConversationMenu, storeSessionId, clearStoredSession, formatHistoryTime, requestContextRefresh } from "./core.js";
import { appendSources, attachDigitalAction, restoreEmptyState, updateSpeechButtons, renderTurn, renderMessage, createStreamingReply, setStreamingRoute, completeStreamingReply, scrollMessagesToEnd, appendMemoryUpdates } from "./messages.js";

let activeWait = null;

async function requestIdFor(sessionId, question, previousId) {
  const key = "huning_digital_last_" + sessionId;
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(question));
  const signature = Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
  const [savedId, savedSignature] = (sessionStorage.getItem(key) || "").split(":");
  const id = previousId || (isUuid(savedId) && savedSignature === signature ? savedId : createTurnId());
  sessionStorage.setItem(key, id + ":" + signature);
  return id;
}

async function editDigital(turn) {
  if (state.busy) return;
  if (turn.status === "failed") await requestIdFor(state.sessionId, turn.user_text, turn.turn_id);
  elements.digitalHelp.checked = true;
  elements.digitalHelp.dispatchEvent(new Event("change"));
  elements.messageInput.value = turn.user_text;
  elements.messageInput.dispatchEvent(new Event("input"));
  elements.messageInput.focus();
}

function clearCards() {
  elements.digitalCards.replaceChildren();
  elements.digitalCards.hidden = true;
}

async function lookupCards() {
  const q = elements.messageInput.value.trim(), session = state.sessionId, epoch = state.authEpoch;
  clearCards();
  if (!q) { elements.messageInput.reportValidity(); return; }
  const pane = elements.digitalCards;
  try {
    const cards = await request(API_ROOT + "/digital-cards", { method:"POST", body:JSON.stringify({question:q}) });
    if (session !== state.sessionId || epoch !== state.authEpoch || !elements.digitalHelp.checked || q !== elements.messageInput.value.trim()) return;
    pane.hidden = false;
    pane.textContent = cards.length ? "本地资料，供您自行核对" : "本地资料暂未覆盖这个问题，可向现场工作人员核对。";
    for (const card of cards) {
      const details = document.createElement("details"), title = document.createElement("summary"), text = document.createElement("p");
      title.textContent = card.title; text.textContent = card.content;
      details.append(title, text); appendSources(details, [card]); pane.append(details);
    }
  } catch (error) {
    if (epoch === state.authEpoch && session === state.sessionId && q === elements.messageInput.value.trim() && elements.digitalHelp.checked) {
      pane.hidden = false; pane.textContent = error.message;
    }
  }
}

async function createSession() {
  const payload = await request(`${API_ROOT}/sessions`, {
    method: "POST",
    body: JSON.stringify({}),
  });
  if (!payload || !isUuid(payload.session_id)) {
    throw new ApiError(502, "暂时无法开始对话，请稍后再试。");
  }
  storeSessionId(payload.session_id);
  return payload.session_id;
}

async function ensureSession() {
  return state.sessionId || createSession();
}

async function loadTurns(before = null) {
  const sessionId = state.sessionId;
  const payload = await request(
    `${API_ROOT}/sessions/${encodeURIComponent(sessionId)}/turns/page${before ? `?before=${before}` : ""}`,
  );
  if (sessionId !== state.sessionId) return;
  const turns = Array.isArray(payload)
    ? payload
    : payload && Array.isArray(payload.turns)
      ? payload.turns
      : [];
  const previousNodes = before ? Array.from(elements.messages.children) : [];
  const previousTop = elements.messages.scrollTop;
  const previousHeight = elements.messages.scrollHeight;
  if (!before) restoreEmptyState();
  elements.messages.querySelector(".earlier-messages")?.remove();
  turns.forEach(turn => renderTurn(turn, { historical: Boolean(before), onEdit: editDigital,
    onRefresh: () => loadTurns().catch(error => setLiveStatus(error.message, true)) }));
  if (before) previousNodes.filter(node => !node.classList.contains("earlier-messages"))
    .forEach(node => elements.messages.append(node));
  state.historyCursor = payload.next_cursor || null;
  if (state.historyCursor) {
    const more = document.createElement("button");
    more.type = "button";
    more.className = "earlier-messages";
    more.textContent = "看看更早的聊天";
    more.addEventListener("click", async () => {
      if (state.busy) return;
      const epoch = state.authEpoch;
      more.disabled = true;
      try { await loadTurns(state.historyCursor); }
      catch (error) {
        if (WORKBENCH && epoch !== state.authEpoch) return;
        more.disabled = false;
        setLiveStatus(error.message, true);
      }
    });
    elements.messages.prepend(more);
  }
  if (before) elements.messages.scrollTop = previousTop + elements.messages.scrollHeight - previousHeight;
  else scrollMessagesToEnd(true);
  updateSpeechButtons();
}

async function selectHistorySession(sessionId) {
  if (!isUuid(sessionId) || state.busy) {
    return;
  }
  clearCards();
  const previousSessionId = state.sessionId;
  const epoch = state.authEpoch;
  elements.historyDialog.close();
  setBusy(true);
  setLiveStatus("正在恢复对话…");
  try {
    window.speechSynthesis?.cancel();
    storeSessionId(sessionId);
    await loadTurns();
    setLiveStatus("已恢复这次对话。");
  } catch (error) {
    if (WORKBENCH && epoch !== state.authEpoch) return;
    if (isUuid(previousSessionId)) {
      storeSessionId(previousSessionId);
    } else {
      clearStoredSession();
    }
    setLiveStatus(error.message || "暂时无法恢复对话。", true);
  } finally {
    if (!WORKBENCH || epoch === state.authEpoch) {
      setBusy(false);
      elements.messageInput.focus();
    }
  }
}

function renderHistoryList(sessions) {
  elements.historyList.replaceChildren();
  const normalized = Array.isArray(sessions)
    ? sessions.filter((session) => session && isUuid(session.session_id))
    : [];
  elements.historyEmpty.hidden = normalized.length > 0;
  normalized.forEach((session) => {
    const item = document.createElement("div");
    item.className = "management-item";
    if (session.session_id === state.sessionId) {
      item.classList.add("current");
    }
    const title = document.createElement("p");
    title.className = "management-item-title";
    title.textContent = String(session.title || "新对话");
    const meta = document.createElement("p");
    meta.className = "management-item-meta";
    meta.textContent = formatHistoryTime(session.updated_at || session.created_at);
    const actions = document.createElement("div");
    actions.className = "management-item-actions";
    const openButton = document.createElement("button");
    openButton.type = "button";
    openButton.textContent = session.session_id === state.sessionId ? "当前对话" : "打开";
    openButton.disabled = session.session_id === state.sessionId;
    openButton.addEventListener("click", () => selectHistorySession(session.session_id));
    actions.append(openButton);
    item.append(title, meta, actions);
    elements.historyList.append(item);
  });
}

async function loadHistoryList() {
  const sessions = await request(`${API_ROOT}/sessions`);
  renderHistoryList(sessions);
  return Array.isArray(sessions) ? sessions : [];
}

function resizeComposer() {
  elements.messageInput.style.height = "auto";
  elements.messageInput.style.height = `${Math.min(elements.messageInput.scrollHeight, 124)}px`;
}

export async function bootstrap() {
  const epoch = state.authEpoch;
  restoreEmptyState();
  if (!hasAccess()) {
    showTokenDialog();
    return;
  }
  setBusy(true);
  setLiveStatus("正在准备对话…");
  try {
    if (!state.sessionId) {
      await createSession();
    }
    try {
      await loadTurns();
    } catch (error) {
      if (
        !(error instanceof ApiError)
        || (error.status !== 404 && error.status !== 422)
      ) {
        throw error;
      }
      clearStoredSession();
      await createSession();
      restoreEmptyState();
    }
    setLiveStatus("可以开始聊天了。");
  } catch (error) {
    if (WORKBENCH && epoch !== state.authEpoch) return;
    setLiveStatus(error.message || "暂时无法开始对话。", true);
    renderMessage("status", "暂时无法开始对话，请稍后再试。", {
      error: true,
      transient: true,
    });
  } finally {
    if (!WORKBENCH || epoch === state.authEpoch) {
      setBusy(false);
      updateSpeechButtons();
      if (WORKBENCH && state.adminAuthenticated) requestContextRefresh();
    }
  }
}

export function initializeChat() {
  elements.digitalHelp.addEventListener("change", () => {
    elements.lookupDigital.hidden = !elements.digitalHelp.checked;
    clearCards();
  });
  elements.lookupDigital.addEventListener("click", lookupCards);
  elements.stopDigital.addEventListener("click", () => activeWait?.abort());
  elements.messageInput.addEventListener("input", () => {
    clearCards();
    elements.characterCount.textContent = `${elements.messageInput.value.length} / ${MAX_MESSAGE_LENGTH}`;
    resizeComposer();
  });
  
  elements.messageInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      elements.composer.requestSubmit();
    }
  });
  
  elements.composer.addEventListener("submit", async (event) => {
    event.preventDefault();
    const epoch = state.authEpoch;
    if (state.busy) {
      return;
    }
    const message = elements.messageInput.value.trim();
    if (!message || message.length > MAX_MESSAGE_LENGTH) {
      setLiveStatus("请输入 1—1000 个字符。", true);
      elements.messageInput.focus();
      return;
    }
    if (!hasAccess()) {
      showTokenDialog("请先输入访问码。");
      return;
    }
  
    setBusy(true);
    window.speechSynthesis?.cancel();
    state.speaking = false;
    elements.messageInput.value = "";
    elements.messageInput.dispatchEvent(new Event("input"));
    const startedAt = new Date().toISOString();
    renderMessage("user", message, { createdAt: startedAt });
    const pending = renderMessage("status", "小宁正在回复…", { transient: true });
    scrollMessagesToEnd(true);
    setLiveStatus("小宁正在回复…");
  
    const digital = elements.digitalHelp.checked;
    const controller = digital ? new AbortController() : null;
    activeWait = controller;
    elements.stopDigital.hidden = !digital;
    let sessionId, turnId;
    let stream = null;
    let doneReceived = false;
    let inputRestored = false;
  
    function ensureStream() {
      if (!stream) {
        pending.remove();
        stream = createStreamingReply(startedAt);
      }
      return stream;
    }
  
    try {
      sessionId = await ensureSession();
      turnId = digital ? await requestIdFor(sessionId, message) : createTurnId();
      await streamTurn(sessionId, {
        turn_id: turnId,
        mode: digital ? "digital_help" : "chat",
        message,
      }, async (eventName, payload) => {
        if (controller?.signal.aborted) return;
        if (eventName === "meta") {
          if (digital && payload.route !== "safety") ensureStream().messageText.textContent = "正在查找资料并整理回答…";
          setStreamingRoute(ensureStream(), payload.route);
          return;
        }
        if (eventName === "delta") {
          const delta = payload.delta ?? payload.text ?? payload.content;
          if (typeof delta === "string" && delta) {
            const activeStream = ensureStream();
            if (activeStream.messageText.textContent.length + delta.length > MAX_REPLY_LENGTH) {
              throw new ApiError(502, "回复内容过长，请再试一次。");
            }
            activeStream.messageText.textContent += delta;
            scrollMessagesToEnd();
          }
          return;
        }
        if (eventName === "done") {
          const response = payload.response || payload.turn || payload;
          completeStreamingReply(ensureStream(), response);
          if (digital) {
            sessionStorage.removeItem("huning_digital_last_" + sessionId);
            attachDigitalAction(ensureStream().card, "修改问题再问", () => editDigital({user_text:message}));
          }
          doneReceived = true;
          inputRestored = true;
          if (!digital) setBusy(false);
          setLiveStatus("小宁已经回复。");
          elements.messageInput.focus();
          if (WORKBENCH) requestContextRefresh();
          return;
        }
        if (eventName === "memory") {
          const activeStream = ensureStream();
          appendMemoryUpdates(
            activeStream.card,
            payload.updates,
            activeStream.seenMemories,
          );
          return;
        }
        if (eventName === "error") {
          throw new ApiError(502, String(payload.message || "这次没有回答成功。"));
        }
        if (eventName === "end" && !doneReceived) {
          throw new ApiError(502, "实时回复提前结束，请再试一次。");
        }
      }, controller?.signal);
      if (!doneReceived) {
        throw new ApiError(502, "暂时没有收到完整回答，请再试一次。");
      }
    } catch (error) {
      pending.remove();
      if (WORKBENCH && epoch !== state.authEpoch) return;
      if (!doneReceived) {
        stream?.wrapper.remove();
        const notice = controller?.signal.aborted ? "已停止等待。已发出的请求可能继续，可刷新查看结果，或重试同一问题。" : error.message;
        if (digital && !elements.messageInput.value) {
          elements.messageInput.value = message;
          elements.messageInput.dispatchEvent(new Event("input"));
        }
        renderMessage("status", notice || "这次没有回答成功，请稍后再试。", {
          error: true,
        });
        setLiveStatus(notice || "这次没有回答成功。", true);
      } else {
        setLiveStatus(error.message || "回答已完成，但记忆更新失败。", true);
      }
    } finally {
      if (activeWait === controller) { activeWait = null; elements.stopDigital.hidden = true; }
      if ((!inputRestored || digital) && (!WORKBENCH || epoch === state.authEpoch)) {
        setBusy(false);
        elements.messageInput.focus();
      }
    }
  });
  
  elements.newSessionButton.addEventListener("click", async () => {
    clearCards();
    closeConversationMenu();
    if (state.busy) {
      return;
    }
    const epoch = state.authEpoch;
    setBusy(true);
    try {
      window.speechSynthesis?.cancel();
      await createSession();
      restoreEmptyState();
      setLiveStatus("已开始新对话。");
      elements.messageInput.focus();
    } catch (error) {
      if (WORKBENCH && epoch !== state.authEpoch) return;
      setLiveStatus(error.message || "暂时无法开始新对话。", true);
    } finally {
      if (!WORKBENCH || epoch === state.authEpoch) setBusy(false);
    }
  });
  
  elements.historyButton.addEventListener("click", async () => {
    const epoch = state.authEpoch;
    closeConversationMenu();
    elements.historyList.replaceChildren();
    elements.historyEmpty.hidden = true;
    elements.historyEmpty.textContent = "还没有历史对话。";
    elements.historyDialog.showModal();
    try {
      await loadHistoryList();
    } catch (error) {
      if (WORKBENCH && epoch !== state.authEpoch) return;
      elements.historyEmpty.hidden = false;
      elements.historyEmpty.textContent = error.message || "暂时无法读取历史对话。";
    }
  });
  
  elements.historyCloseButton.addEventListener("click", () => {
    elements.historyDialog.close();
  });
  
  elements.deleteSessionButton.addEventListener("click", async () => {
    closeConversationMenu();
    if (state.busy || !state.sessionId) {
      return;
    }
    const target = state.sessionId;
    const started = performance.now();
    if (!window.confirm(`删除对话 ${target.slice(0, 8)} 中的全部消息？记录无法恢复，长期记忆保留。请在 30 秒内确认。`)) {
      setLiveStatus("已取消删除，对话仍然保留。");
      return;
    }
    if (performance.now() - started > 30000 || state.sessionId !== target) {
      setLiveStatus("本次确认已过期，对话仍然保留。请重新选择。", true);
      return;
    }
    const epoch = state.authEpoch;
    setBusy(true);
    try {
      try {
        await request(`${API_ROOT}/sessions/${encodeURIComponent(target)}`, {
          method: "DELETE",
        });
      } catch (error) {
        if (!(error instanceof ApiError) || error.status !== 404) {
          throw error;
        }
      }
      window.speechSynthesis?.cancel();
      clearStoredSession();
      const remaining = await loadHistoryList();
      const nextSession = remaining.find((session) => isUuid(session?.session_id));
      if (nextSession) {
        storeSessionId(nextSession.session_id);
        await loadTurns();
      } else {
        await createSession();
        restoreEmptyState();
      }
      setLiveStatus("当前对话已删除，长期记忆仍然保留。");
    } catch (error) {
      if (WORKBENCH && epoch !== state.authEpoch) return;
      setLiveStatus(error.message || "暂时无法删除当前对话。", true);
    } finally {
      if (!WORKBENCH || epoch === state.authEpoch) setBusy(false);
    }
  });
  
  document.addEventListener(EVENTS.AUTH_ENDED, () => {
    elements.historyDialog.close();
    elements.historyList.replaceChildren();
    elements.messageInput.value = "";
    elements.messageInput.dispatchEvent(new Event("input"));
    window.speechSynthesis?.cancel();
    restoreEmptyState();
  });
  resizeComposer();
  updateSpeechButtons();
}
