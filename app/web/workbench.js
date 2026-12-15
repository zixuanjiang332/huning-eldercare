import { WORKBENCH, LOCAL_ACCESS, EVENTS, elements, state, logoutAdmin, setBusy } from "./core.js";
import { refreshProfile } from "./memory.js";

function selectWorkbenchPanel(panel) {
  document.body.dataset.panel = panel;
  document.querySelectorAll("button[data-panel]").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.panel === panel));
  });
  const skip = document.querySelector(".skip-link");
  skip.href = panel === "profile" ? "#memoryAddToggle" : "#messageInput";
  skip.textContent = panel === "profile" ? "跳到画像操作" : "跳到聊天输入框";
  if (panel === "profile") refreshProfile();
}

export function initializeWorkbench() {
  if (!WORKBENCH) return;
  document.title = "护宁智伴 · 工作台";
  document.querySelector("h1").textContent = "护宁智伴";
  document.querySelector(".subtitle").textContent = "情感呵护工作台";
  document.querySelectorAll(".workbench-only").forEach(node => { node.hidden = false; });
  document.getElementById("chatActions").append(elements.historyButton, elements.newSessionButton, elements.conversationMenu);
  const menu = elements.conversationMenu.querySelector("summary");
  menu.textContent = "⋯";
  menu.setAttribute("aria-label", "对话选项");
  document.getElementById("profileContent").append(elements.memoryDialog.querySelector(".dialog-body"));
  elements.memoryCloseButton.hidden = true;
  elements.memoryButton.hidden = true;
  elements.adminLogoutButton.hidden = LOCAL_ACCESS;
  elements.workspace.inert = !state.adminAuthenticated;
  selectWorkbenchPanel("chat");
  document.querySelectorAll("button[data-panel]").forEach(button => {
    button.addEventListener("click", () => selectWorkbenchPanel(button.dataset.panel));
  });
  elements.adminLogoutButton.addEventListener("click", logoutAdmin);
  document.addEventListener(EVENTS.AUTH_READY, refreshProfile);
  document.addEventListener(EVENTS.AUTH_ENDED, () => selectWorkbenchPanel("chat"));
  setBusy(false);
}

export function showProfile() {
  selectWorkbenchPanel("profile");
}
