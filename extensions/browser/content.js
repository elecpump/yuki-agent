function visibleTextFromDocument() {
  const walker = document.createTreeWalker(
    document.body || document.documentElement, NodeFilter.SHOW_TEXT
  );
  const page = [], viewport = [];
  let length = 0, visibleLength = 0;
  while (walker.nextNode()) {
    const node = walker.currentNode;
    const parent = node.parentElement;
    const text = node.textContent.replace(/\s+/g, " ").trim();
    if (!parent || !text || parent.closest("script,style,noscript,[hidden]")) continue;
    const style = window.getComputedStyle(parent);
    if (style.visibility === "hidden" || style.display === "none") continue;
    const rect = parent.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const role = parent.getAttribute("role") || parent.tagName.toLowerCase();
    const line = /^(h[1-6]|button|heading|link)$/.test(role) ? `[${role}] ${text}` : text;
    if (length < 50000) {
      page.push(line);
      length += line.length + 1;
    }
    if (rect.bottom > 0 && rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth) {
      viewport.push(line);
      visibleLength += line.length + 1;
    }
    if (length >= 50000 && visibleLength >= 50000) break;
  }
  return { text: page.join("\n").slice(0, 50000), viewport: viewport.join("\n").slice(0, 50000) };
}

function sendSnapshot(refresh = false) {
  if (document.hidden || (!refresh && !document.hasFocus())) return;
  chrome.runtime.sendMessage({
    kind: "yuki_dom_text",
    title: document.title || "",
    url: location.href,
    ...visibleTextFromDocument(),
    scroll_percent: Math.round(
      (window.scrollY / Math.max(1, document.documentElement.scrollHeight - innerHeight)) * 100
    ),
    ts: Date.now() / 1000,
    refresh
  });
}

let timer = null;
function scheduleSnapshot() {
  clearTimeout(timer);
  timer = setTimeout(() => sendSnapshot(), 150);
}

chrome.runtime.onMessage.addListener(message => {
  if (message.kind === "yuki_refresh") sendSnapshot(true);
});
window.addEventListener("focus", scheduleSnapshot, true);
window.addEventListener("scroll", scheduleSnapshot, { passive: true });
document.addEventListener("visibilitychange", scheduleSnapshot);
scheduleSnapshot();
