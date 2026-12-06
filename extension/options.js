// The options page: the server address and the token, kept in chrome.storage.local.
import { hostPermission, isToken, meRequest, serverOrigin } from "./lib.js";

const $ = (id) => document.getElementById(id);
const show = (text) => {
  $("status").textContent = text;
};

function read() {
  const server = serverOrigin($("server").value);
  const token = $("token").value.trim();
  if (!isToken(token)) throw new Error("That doesn't look like a Logr access token (it starts with logr_pat_).");
  return { server, token };
}

// Runs straight from a click: the browser only asks for a permission then.
async function allow(server) {
  const origins = [hostPermission(server)];
  if (await chrome.permissions.contains({ origins })) return true;
  return chrome.permissions.request({ origins });
}

async function test({ server, token }) {
  const req = meRequest(server, token);
  let res;
  try {
    res = await fetch(req.url, req.init);
  } catch {
    return show("Couldn't reach that address.");
  }
  if (res.status === 401) return show("Logr didn't accept the token: it may be revoked or expired.");
  const me = await res.json().catch(() => null);
  if (!res.ok || !me?.user) return show(`That address answered ${res.status}, but not like a Logr server.`);
  show(`Connected as ${me.user.name || me.user.login || "you"}.`);
}

$("form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const config = read();
    if (!(await allow(config.server))) return show("The extension needs permission to reach your Logr server.");
    await chrome.storage.local.set(config);
    show("Saved.");
  } catch (err) {
    show(err.message);
  }
});

$("test").addEventListener("click", async () => {
  try {
    const config = read();
    if (!(await allow(config.server))) return show("The extension needs permission to reach your Logr server.");
    await test(config);
  } catch (err) {
    show(err.message);
  }
});

$("forget").addEventListener("click", async () => {
  const { server } = await chrome.storage.local.get("server");
  await chrome.storage.local.clear();
  if (server) await chrome.permissions.remove({ origins: [hostPermission(server)] }).catch(() => {});
  $("server").value = "";
  $("token").value = "";
  show("Forgotten.");
});

chrome.storage.local.get(["server", "token"]).then(({ server, token }) => {
  if (server) $("server").value = server;
  if (token) $("token").value = token;
});
