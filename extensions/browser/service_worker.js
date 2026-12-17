const HOST = "com.yuki.dom_text";
let port;

function nativeHost() {
  if (port) return port;
  const connection = chrome.runtime.connectNative(HOST);
  port = connection;
  connection.onDisconnect.addListener(() => {
    if (port === connection) port = undefined;
    if (chrome.runtime.lastError) console.debug(chrome.runtime.lastError.message);
  });
  connection.onMessage.addListener(async request => {
    if (request.kind !== "yuki_refresh") return;
    try {
      const tab = await chrome.tabs.get(request.tab_id);
      if (tab.active && tab.windowId === request.window_id) {
        await chrome.tabs.sendMessage(tab.id, { kind: "yuki_refresh" },
          { documentId: request.document_id });
      }
    } catch {
      // A navigated or closed document cannot satisfy this request.
    }
  });
  return connection;
}

chrome.runtime.onMessage.addListener((message, sender) => {
  if (message.kind !== "yuki_dom_text" || !sender.tab?.active || sender.frameId !== 0) return;
  nativeHost().postMessage({
    ...message,
    tab_id: sender.tab.id,
    window_id: sender.tab.windowId,
    document_id: sender.documentId
  });
});
