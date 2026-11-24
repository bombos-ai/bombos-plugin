// Service worker: owns all work, so it survives the popup closing. The popup
// only sends messages here and reads chrome.storage.local.

import { makeClaudeApi, CLAUDE_ORIGIN } from "./lib/claude_api.js";
import { makeBombos } from "./lib/bombos.js";
import {
  runLiveCycle, countPastChats, sendPastChats, cancelPastChats, appendLog, projectSides, setProjectSide,
} from "./lib/sync.js";

const LIVE_ALARM = "live-sync";
const RESUME_ALARM = "past-resume";
const LIVE_MINUTES = 20;
const PAUSE_MS = 500;
const QUIET_MS = 10 * 60 * 1000;
const storage = chrome.storage.local;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const now = () => Date.now();

// Transport for claude.ai. Uses the browser's own login cookies from the
// service worker. If Chrome does not send them from here, swap this one line
// to `fetchJsonInTab`.
const fetchJson = fetchJsonFromWorker;

async function fetchJsonFromWorker(url) {
  const r = await fetch(url, { credentials: "include", headers: { Accept: "application/json" } });
  return { status: r.status, retryAfter: r.headers.get("Retry-After"), body: r.status === 200 ? await r.json() : null };
}

// Fallback: run the same GET inside an open claude.ai tab, as the page itself.
async function fetchJsonInTab(url) {
  const [tab] = await chrome.tabs.query({ url: `${CLAUDE_ORIGIN}/*` });
  if (!tab) return { status: 401, retryAfter: null, body: null };
  const [{ result }] = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    args: [url],
    func: async (u) => {
      const r = await fetch(u, { credentials: "include", headers: { Accept: "application/json" } });
      return { status: r.status, retryAfter: r.headers.get("Retry-After"), body: r.status === 200 ? await r.json() : null };
    },
  });
  return result;
}
void fetchJsonInTab;

async function deps() {
  const { config = {} } = await storage.get(["config"]);
  if (!config.url || !config.token) throw new Error("set the Bombos URL and personal token first");
  return {
    api: makeClaudeApi({ fetchJson, sleep }),
    bombos: makeBombos({ fetch: (...a) => fetch(...a), url: config.url, token: config.token }),
    storage, now, sleep, pauseMs: PAUSE_MS, quietMs: QUIET_MS,
  };
}

// One job at a time: live sync and past chats never interleave their requests.
let busy = Promise.resolve();
function exclusive(job) {
  const run = busy.then(job).catch(async (e) => {
    await storage.set({ status: e.message });
    await appendLog(storage, now, e.message);
  });
  busy = run;
  return run;
}

async function resumePastIfQueued() {
  const { past } = await storage.get(["past"]);
  if (past?.phase !== "sending") {
    await chrome.alarms.clear(RESUME_ALARM);
    return;
  }
  await chrome.alarms.create(RESUME_ALARM, { periodInMinutes: 1 });
  await exclusive(async () => sendPastChats(await deps()));
  const after = (await storage.get(["past"])).past;
  if (after?.phase !== "sending") await chrome.alarms.clear(RESUME_ALARM);
}

async function applyLiveSwitch() {
  const { config = {} } = await storage.get(["config"]);
  if (config.liveSync) await chrome.alarms.create(LIVE_ALARM, { periodInMinutes: LIVE_MINUTES });
  else await chrome.alarms.clear(LIVE_ALARM);
}

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === LIVE_ALARM) await exclusive(async () => runLiveCycle(await deps()));
  if (alarm.name === LIVE_ALARM || alarm.name === RESUME_ALARM) await resumePastIfQueued();
});

chrome.runtime.onStartup.addListener(async () => {
  await applyLiveSwitch();
  await resumePastIfQueued();
});
chrome.runtime.onInstalled.addListener(applyLiveSwitch);

async function handle(msg) {
  switch (msg.type) {
    case "save": {
      const { config = {} } = await storage.get(["config"]);
      await storage.set({
        config: { ...config, url: msg.url, token: msg.token },
        org: msg.org || null,
        orgName: msg.orgName || null,
      });
      return { ok: true };
    }
    case "test": {
      const d = await deps();
      const r = await d.bombos.estimate({ chats: 0, turns: 0, characters: 0 });
      if (r.status === 200 && typeof r.body?.usd === "number") return { ok: true, text: "Connected to Bombos" };
      return { ok: false, text: `Bombos answered HTTP ${r.status}: ${r.body?.detail ?? ""}` };
    }
    case "orgs": {
      const d = await deps();
      return { ok: true, orgs: await d.api.listOrgs() };
    }
    case "live": {
      const { config = {} } = await storage.get(["config"]);
      await storage.set({ config: { ...config, liveSync: msg.on } });
      await applyLiveSwitch();
      if (msg.on) exclusive(async () => runLiveCycle(await deps()));
      return { ok: true };
    }
    case "count":
      exclusive(async () => countPastChats(await deps(), { since: msg.since || null, max: Number(msg.max) || 0, uuids: Array.isArray(msg.uuids) ? msg.uuids : null }));
      return { ok: true };
    case "send": {
      const { past } = await storage.get(["past"]);
      if (!Array.isArray(past?.queue) || past.phase === "counting") return { ok: false, text: "count your past chats first" };
      await storage.set({ past: { ...past, phase: "sending" } });
      resumePastIfQueued();
      return { ok: true };
    }
    case "cancel":
      await cancelPastChats(storage);
      return { ok: true };
    case "privacy":
      return { ok: true, rows: await projectSides(await deps()) };
    case "setPrivacy":
      await setProjectSide(await deps(), msg.project, msg.side);
      return { ok: true };
    default:
      return { ok: false, text: `unknown message ${msg.type}` };
  }
}

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  handle(msg).then(reply, (e) => {
    appendLog(storage, now, e.message);
    reply({ ok: false, text: e.message });
  });
  return true;
});
