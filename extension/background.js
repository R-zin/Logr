// "Save to Logr": click the button to send this tab (or the text selected in it)
// to your Logr server, then check the draft it makes.
import { buildRequest, chooseInput, draftId, errorMessage, hostPermission, reviewUrl } from "./lib.js";

async function settings() {
  const { server, token } = await chrome.storage.local.get(["server", "token"]);
  return server && token ? { server, token } : null;
}

async function selectionIn(tabId) {
  try {
    const [res] = await chrome.scripting.executeScript({
      target: { tabId },
      func: () => String(globalThis.getSelection?.() ?? ""),
    });
    return typeof res?.result === "string" ? res.result : "";
  } catch {
    return ""; // a page the extension may not read (the browser's own pages, the web store)
  }
}

async function say(tabId, text, title) {
  await chrome.action.setBadgeText({ tabId, text });
  await chrome.action.setTitle({ tabId, title: title ? `Save to Logr: ${title}` : "Save to Logr" });
}

async function save(tab) {
  const config = await settings();
  if (!config) return chrome.runtime.openOptionsPage();
  if (!(await chrome.permissions.contains({ origins: [hostPermission(config.server)] }))) {
    return chrome.runtime.openOptionsPage(); // the options page asks for it (that needs a click)
  }
  const input = chooseInput(tab.url ?? "", await selectionIn(tab.id));
  if (input.error) return say(tab.id, "!", input.error);
  await say(tab.id, "…", "sending");
  const req = buildRequest(config.server, config.token, input);
  let res;
  try {
    res = await fetch(req.url, req.init);
  } catch {
    return say(tab.id, "!", "couldn't reach your Logr server");
  }
  const body = await res.json().catch(() => null);
  if (!res.ok) return say(tab.id, "!", errorMessage(res.status, body));
  const id = draftId(body);
  if (id === null) return say(tab.id, "!", "Logr's answer had no draft");
  await say(tab.id, "", "");
  await chrome.tabs.create({ url: reviewUrl(config.server, id), index: tab.index + 1 });
}

chrome.action.onClicked.addListener((tab) => {
  save(tab).catch(() => say(tab.id, "!", "something went wrong"));
});
