// Native module entry: modules stay private to this graph; no window state or token exports.
import { EVENTS, initializeAccess } from "./core.js";
import { initializeMessages } from "./messages.js";
import { initializeChat, bootstrap } from "./chat.js";
import { initializeMemory } from "./memory.js";
import { initializeWorkbench, showProfile } from "./workbench.js";

async function start() {
  initializeMessages();
  initializeChat();
  initializeMemory(showProfile);
  initializeWorkbench();
  initializeAccess();
  document.addEventListener(EVENTS.AUTH_READY, bootstrap);
  document.querySelector(".app-shell").inert = false;
  document.getElementById("startupNotice").hidden = true;
  await bootstrap();
}

start().catch(() => {
  const notice = document.getElementById("startupNotice");
  notice.hidden = false;
  notice.querySelector("p").textContent = "页面没有加载完成，请重新加载后再试。";
});
