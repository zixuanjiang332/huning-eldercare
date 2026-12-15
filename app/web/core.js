export const API_ROOT = "/api/v1/companion";

export const WORKBENCH = document.body.dataset.workbench === "true";
export const LOCAL_ACCESS = document.body.dataset.localAccess === "true";

const TOKEN_STORAGE_KEY = "huning_companion_token";

const SESSION_STORAGE_KEY = WORKBENCH ? "huning_admin_session_id" : "huning_companion_session_id";

export const MAX_MESSAGE_LENGTH = 1000;

export const MAX_REPLY_LENGTH = 300;

export const WELCOME_REPLY = "您好，我是 AI 小宁。今天想聊些什么？";

export const MEMORY_CATEGORIES = {
  emotion: "情感状态", physical: "身体情况", address: "称呼", preference: "交流偏好",
  relationship: "社交关系", interest: "兴趣", routine: "习惯", event: "近期事情", note: "其他",
};

export const elements = {
  composer: document.getElementById("composer"),
  digitalHelp: document.getElementById("digitalHelp"),
  lookupDigital: document.getElementById("lookupDigital"),
  stopDigital: document.getElementById("stopDigital"),
  digitalCards: document.getElementById("digitalCards"),
  messageInput: document.getElementById("messageInput"),
  sendButton: document.getElementById("sendButton"),
  characterCount: document.getElementById("characterCount"),
  messages: document.getElementById("messages"),
  latestMessageButton: document.getElementById("latestMessageButton"),
  newSessionButton: document.getElementById("newSessionButton"),
  historyButton: document.getElementById("historyButton"),
  memoryButton: document.getElementById("memoryButton"),
  deleteSessionButton: document.getElementById("deleteSessionButton"),
  conversationMenu: document.getElementById("conversationMenu"),
  liveStatus: document.getElementById("liveStatus"),
  speechControls: document.getElementById("speechControls"),
  speakButton: document.getElementById("speakButton"),
  stopSpeakButton: document.getElementById("stopSpeakButton"),
  tokenDialog: document.getElementById("tokenDialog"),
  tokenForm: document.getElementById("tokenForm"),
  tokenInput: document.getElementById("tokenInput"),
  tokenError: document.getElementById("tokenError"),
  tokenSubmitButton: document.getElementById("tokenSubmitButton"),
  historyDialog: document.getElementById("historyDialog"),
  historyList: document.getElementById("historyList"),
  historyEmpty: document.getElementById("historyEmpty"),
  historyCloseButton: document.getElementById("historyCloseButton"),
  memoryDialog: document.getElementById("memoryDialog"),
  memoryList: document.getElementById("memoryList"),
  memoryEmpty: document.getElementById("memoryEmpty"),
  memoryDialogStatus: document.getElementById("memoryDialogStatus"),
  memoryCloseButton: document.getElementById("memoryCloseButton"),
  memoryAddToggle: document.getElementById("memoryAddToggle"),
  memoryAddCancel: document.getElementById("memoryAddCancel"),
  memoryAddEventAt: document.getElementById("memoryAddEventAt"),
  importFile: document.getElementById("importFile"),
  importButton: document.getElementById("importButton"),
  importList: document.getElementById("importList"),
  importStatus: document.getElementById("importStatus"),
  memoryAddForm: document.getElementById("memoryAddForm"),
  memoryAddContent: document.getElementById("memoryAddContent"),
  memoryAddCategory: document.getElementById("memoryAddCategory"),
  memoryAddButton: document.getElementById("memoryAddButton"),
  workspace: document.getElementById("workspace"),
  profilePanel: document.getElementById("profilePanel"),
  adminLogoutButton: document.getElementById("adminLogoutButton"),
};

export function isUuid(value) {
  return typeof value === "string"
    && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value);
}

function loadStoredSessionId() {
  const stored = localStorage.getItem(SESSION_STORAGE_KEY);
  if (stored && !isUuid(stored)) {
    localStorage.removeItem(SESSION_STORAGE_KEY);
    return null;
  }
  return stored;
}

export const state = {
  sessionId: loadStoredSessionId(),
  busy: false,
  lastReply: WELCOME_REPLY,
  speaking: false,
  memoryLoad: 0,
  historyCursor: null,
  adminToken: "",
  adminAuthenticated: LOCAL_ACCESS,
  authEpoch: 0,
  authController: new AbortController(),
  memoryMutations: 0,
  memoryEpoch: null,
  memoryNextExpiry: null,
};

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export function hasAccess() {
  return LOCAL_ACCESS || Boolean(getToken());
}

export function authHeaders() {
  return LOCAL_ACCESS ? { "X-Huning-Local": "1" } : { "X-Companion-Token": getToken() };
}

export function getToken() {
  return WORKBENCH ? state.adminToken : sessionStorage.getItem(TOKEN_STORAGE_KEY) || "";
}

export function createTurnId() {
  if (typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  if (typeof crypto.getRandomValues !== "function") {
    throw new ApiError(0, "当前浏览器无法安全创建消息编号，请更换浏览器后再试。");
  }
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0"));
  return `${hex.slice(0, 4).join("")}-${hex.slice(4, 6).join("")}-${hex.slice(6, 8).join("")}-${hex.slice(8, 10).join("")}-${hex.slice(10).join("")}`;
}

export function setLiveStatus(message, isError = false) {
  elements.liveStatus.textContent = message;
  elements.liveStatus.dataset.error = isError ? "true" : "false";
  elements.liveStatus.classList.toggle("visually-hidden", !isError);
  elements.liveStatus.classList.toggle("composer-status", isError);
}

export function closeConversationMenu() {
  elements.conversationMenu.open = false;
}

export function setBusy(isBusy) {
  state.busy = isBusy;
  const unavailable = isBusy || (WORKBENCH && !state.adminAuthenticated);
  elements.sendButton.disabled = unavailable;
  elements.digitalHelp.disabled = unavailable;
  elements.lookupDigital.disabled = unavailable;
  elements.newSessionButton.disabled = unavailable;
  elements.historyButton.disabled = unavailable;
  elements.memoryButton.disabled = unavailable;
  elements.deleteSessionButton.disabled = unavailable || !state.sessionId;
  elements.sendButton.querySelector("span").textContent = isBusy ? "回复中…" : "发送";
  elements.messages.setAttribute("aria-busy", isBusy ? "true" : "false");
}

export function showTokenDialog(message = "") {
  elements.tokenError.textContent = message;
  if (!elements.tokenDialog.open) {
    elements.tokenDialog.showModal();
  }
  window.setTimeout(() => elements.tokenInput.focus(), 0);
}

function closeTokenDialog() {
  if (elements.tokenDialog.open) {
    elements.tokenDialog.close();
  }
  elements.tokenInput.value = "";
  elements.tokenError.textContent = "";
}

function normalizeErrorDetail(payload, fallback) {
  if (payload && typeof payload.detail === "string") {
    return payload.detail;
  }
  return fallback;
}

export async function request(path, options = {}) {
  const token = getToken();
  const epoch = state.authEpoch;
  if (!hasAccess()) {
    showTokenDialog("请先输入访问码。");
    throw new ApiError(401, "缺少访问码");
  }

  const headers = new Headers(options.headers || {});
  headers.set("Accept", "application/json");
  if (LOCAL_ACCESS) headers.set("X-Huning-Local", "1");
  else headers.set(path.startsWith("/api/v1/admin/") ? "X-Admin-Token" : "X-Companion-Token", token);
  if (options.body !== undefined && typeof options.body === "string" && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const memoryMutation = WORKBENCH && path.startsWith(`${API_ROOT}/memories`)
    && ["POST", "PATCH", "DELETE"].includes(options.method);
  if (memoryMutation) {
    state.memoryLoad += 1;
    state.memoryMutations += 1;
  }
  try {
    let response;
    try {
      response = await fetch(path, { ...options, headers, signal: WORKBENCH ? state.authController.signal : options.signal });
    } catch (_error) {
      throw new ApiError(0, "暂时无法连接，请稍后再试。");
    }

    let payload = null;
    if (response.status !== 204) {
      try {
        payload = await response.json();
      } catch (_error) {
        payload = null;
      }
    }
    if (WORKBENCH && epoch !== state.authEpoch) throw new ApiError(401, "管理会话已结束。");

    if (!response.ok) {
      if (response.status === 401) {
        if (LOCAL_ACCESS) throw new ApiError(401, "访问已失效，请重新打开页面。");
        if (WORKBENCH) logoutAdmin();
        else sessionStorage.removeItem(TOKEN_STORAGE_KEY);
        showTokenDialog("访问码不正确，请重新输入。");
      }
      throw new ApiError(
        response.status,
        normalizeErrorDetail(payload, `请求失败（${response.status}）`),
      );
    }
    return payload;
  } finally {
    if (memoryMutation && epoch === state.authEpoch) {
      state.memoryMutations -= 1;
      requestContextRefresh(false);
    }
  }
}

function parseSseBlock(block) {
  let eventName = "message";
  const dataLines = [];
  block.split(/\r\n|\r|\n/).forEach((line) => {
    if (line.startsWith("event:")) {
      eventName = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).replace(/^ /, ""));
    }
  });
  if (!dataLines.length) {
    return null;
  }
  try {
    return { name: eventName, payload: JSON.parse(dataLines.join("\n")) };
  } catch (_error) {
    throw new ApiError(502, "收到了无法识别的回复数据。");
  }
}

export async function streamTurn(sessionId, body, onEvent, waitSignal) {
  const epoch = state.authEpoch;
  if (!hasAccess()) {
    showTokenDialog("请先输入访问码。");
    throw new ApiError(401, "缺少访问码");
  }

  let response;
  try {
    response = await fetch(
      `${API_ROOT}/sessions/${encodeURIComponent(sessionId)}/turns/stream`,
      {
        method: "POST",
        headers: {
          "Accept": "text/event-stream",
          "Content-Type": "application/json",
          ...authHeaders(),
        },
        body: JSON.stringify(body),
        signal: WORKBENCH && waitSignal ? AbortSignal.any([state.authController.signal, waitSignal]) : waitSignal || (WORKBENCH ? state.authController.signal : undefined),
      },
    );
  } catch (_error) {
    throw new ApiError(0, "暂时无法连接，请稍后再试。");
  }

  if (!response.ok) {
    let payload = null;
    try {
      payload = await response.json();
    } catch (_error) {
      payload = null;
    }
    if (WORKBENCH && epoch !== state.authEpoch) throw new ApiError(401, "管理会话已结束。");
    if (response.status === 401) {
      if (LOCAL_ACCESS) throw new ApiError(401, "访问已失效，请重新打开页面。");
      if (WORKBENCH) logoutAdmin();
      else sessionStorage.removeItem(TOKEN_STORAGE_KEY);
      showTokenDialog("访问码不正确，请重新输入。");
    }
    throw new ApiError(
      response.status,
      normalizeErrorDetail(payload, `请求失败（${response.status}）`),
    );
  }
  if (!response.body) {
    throw new ApiError(502, "当前浏览器无法接收实时回复。");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let ended = false;

  async function processBlock(block) {
    try {
      if (WORKBENCH && epoch !== state.authEpoch) throw new ApiError(401, "管理会话已结束。");
      const parsed = parseSseBlock(block);
      if (!parsed) {
        return;
      }
      await onEvent(parsed.name, parsed.payload);
      ended = parsed.name === "end";
    } catch (error) {
      try {
        await reader.cancel();
      } catch (_cancelError) {
        // The original stream error is more useful to the user.
      }
      throw error;
    }
  }

  while (!ended) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
    let boundary = buffer.match(/\r\n\r\n|\n\n|\r\r/);
    while (boundary) {
      const block = buffer.slice(0, boundary.index);
      buffer = buffer.slice(boundary.index + boundary[0].length);
      await processBlock(block);
      if (ended) {
        await reader.cancel();
        break;
      }
      boundary = buffer.match(/\r\n\r\n|\n\n|\r\r/);
    }
    if (done) {
      if (buffer.trim()) {
        await processBlock(buffer);
      }
      break;
    }
  }
}

export function storeSessionId(sessionId) {
  state.sessionId = sessionId;
  localStorage.setItem(SESSION_STORAGE_KEY, sessionId);
  elements.deleteSessionButton.disabled = state.busy || (WORKBENCH && !state.adminAuthenticated);
  if (WORKBENCH) requestContextRefresh(false);
}

export function clearStoredSession() {
  state.sessionId = null;
  localStorage.removeItem(SESSION_STORAGE_KEY);
  elements.deleteSessionButton.disabled = true;
}

export function formatTime(value) {
  const date = value ? new Date(value) : new Date();
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  return new Intl.DateTimeFormat("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

export function formatHistoryTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

export function memoryErrorMessage(error) {
  if (error instanceof ApiError && error.status === 409) {
    return "内容已更新，请重新打开这条记忆后修改。";
  }
  return error.message || "暂时无法处理记忆，请稍后再试。";
}

export function textElement(tag, text, className = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className;
  return node;
}

export const EVENTS = Object.freeze({
  AUTH_READY: "huning:auth-ready",
  AUTH_ENDED: "huning:auth-ended",
  CONTEXT_REFRESH: "huning:context-refresh",
});

export function requestContextRefresh(includeMemories = true) {
  document.dispatchEvent(new CustomEvent(EVENTS.CONTEXT_REFRESH, { detail: { includeMemories } }));
}

export function logoutAdmin() {
  if (!WORKBENCH || LOCAL_ACCESS) return;
  // Abort requests and response bodies, then invalidate every old completion callback.
  state.authEpoch += 1;
  state.memoryMutations = 0;
  state.adminToken = "";
  state.adminAuthenticated = false;
  state.authController.abort();
  state.authController = new AbortController();
  state.memoryLoad += 1;
  state.memoryEpoch = null;
  state.memoryNextExpiry = null;
  elements.workspace.inert = true;
  elements.tokenSubmitButton.disabled = false;
  elements.tokenInput.value = "";
  closeConversationMenu();
  clearStoredSession();
  document.dispatchEvent(new Event(EVENTS.AUTH_ENDED));
  setBusy(false);
  showTokenDialog();
}

export function initializeAccess() {
  elements.tokenDialog.addEventListener("cancel", (event) => {
    if (!hasAccess() || (WORKBENCH && !state.adminAuthenticated)) {
      event.preventDefault();
    }
  });
  
  document.addEventListener("click", (event) => {
    if (elements.conversationMenu.open && !elements.conversationMenu.contains(event.target)) {
      closeConversationMenu();
    }
  });
  
  elements.tokenForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const epoch = state.authEpoch;
    const token = elements.tokenInput.value.trim();
    if (!token) {
      elements.tokenError.textContent = "请输入访问码。";
      return;
    }
    let status = null;
    if (WORKBENCH) {
      elements.tokenSubmitButton.disabled = true;
      state.adminToken = token;
      try {
        status = await request("/api/v1/admin/access");
        state.adminAuthenticated = true;
        elements.workspace.inert = false;
        elements.adminLogoutButton.disabled = false;
      } catch (error) {
        if (epoch !== state.authEpoch) return;
        state.adminToken = "";
        elements.tokenError.textContent = error.message || "无法登录管理工作台。";
        return;
      } finally {
        if (epoch === state.authEpoch) elements.tokenSubmitButton.disabled = false;
      }
    } else sessionStorage.setItem(TOKEN_STORAGE_KEY, token);
    closeTokenDialog();
    document.dispatchEvent(new CustomEvent(EVENTS.AUTH_READY, { detail: status }));
  });
}
