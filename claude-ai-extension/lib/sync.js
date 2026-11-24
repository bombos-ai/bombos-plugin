// What to send and when. All state lives in `storage` (chrome.storage.local in
// the extension), written after every chat, so a killed service worker resumes
// where it stopped. The server lands a chat sent twice once, so a repeat is safe.
//
// deps: { api (claude_api), bombos (bombos.js), storage, now(), sleep(ms), pauseMs, quietMs }

import { ApiError, countChat } from "./claude_api.js";
import { NO_PROJECT } from "./bombos.js";

const LOG_LINES = 50;
const EMPTY_COUNTS = { sent: 0, already: 0, refused: 0, errors: 0, not_landed: 0 };

export async function appendLog(storage, now, line) {
  const { log = [] } = await storage.get(["log"]);
  log.push(`${new Date(now()).toISOString()} ${line}`);
  await storage.set({ log: log.slice(-LOG_LINES) });
}

async function bump(storage, field) {
  const { counts = { ...EMPTY_COUNTS } } = await storage.get(["counts"]);
  counts[field] = (counts[field] ?? 0) + 1;
  await storage.set({ counts });
}

const ts = (s) => Date.parse(s);

// A chat goes when it changed since the stamp stored for it (or, never sent,
// since live sync was switched on), has been quiet for `quietMs`, and was not
// refused by Bombos at this same version. Older chats go only through the
// counted past-chat send.
export function selectChats(chats, { stamps, refused, liveSince }, nowMs, quietMs) {
  return chats.filter((c) => {
    const updated = ts(c.updated_at);
    if (!stamps[c.uuid] && liveSince && updated < ts(liveSince)) return false;
    if (stamps[c.uuid] && updated <= ts(stamps[c.uuid])) return false;
    if (refused[c.uuid] && refused[c.uuid].updated_at === c.updated_at) return false;
    return nowMs - updated >= quietMs;
  });
}

async function orgId(d) {
  const { org } = await d.storage.get(["org"]);
  if (org) return org;
  return (await d.api.listOrgs())[0].uuid;
}

async function sha256(text) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(bytes)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// Post a project (details + knowledge files) when its content changed.
// Returns why it failed, or null.
async function sendProject(d, org, projectUuid) {
  const project = await d.api.getProject(org, projectUuid);
  const docs = await d.api.getProjectDocs(org, projectUuid);
  const hash = await sha256(JSON.stringify({ project, docs }));
  const { projectHashes = {} } = await d.storage.get(["projectHashes"]);
  if (projectHashes[projectUuid] === hash) return;
  const r = await d.bombos.postProject(project, docs);
  if (r.status !== 200) {
    const reason = `its project ${project.name ?? projectUuid}: Bombos answered HTTP ${r.status}: ${r.body?.detail ?? ""}`;
    await appendLog(d.storage, d.now, reason);
    return reason;
  }
  projectHashes[projectUuid] = hash;
  await d.storage.set({ projectHashes });
  return null;
}

// Where a chat stands after a send: landed (neither list), refused by Bombos
// (`refused`, not retried until it changes) or failed (`failed`, retried next
// cycle). The popup's tiles count these lists, so a chat that lands later
// stops counting against it.
async function standing(storage, listed, list, reason) {
  const { refused = {}, failed = {} } = await storage.get(["refused", "failed"]);
  delete refused[listed.uuid];
  delete failed[listed.uuid];
  const entry = { uuid: listed.uuid, updated_at: listed.updated_at, reason, name: listed.name ?? null };
  if (list === "refused") refused[listed.uuid] = entry;
  if (list === "failed") failed[listed.uuid] = entry;
  await storage.set({ refused, failed });
}

// Fetch one chat (and its project, once per run) and post it. The chat's
// `updated_at` is stored only after Bombos answered 200.
async function sendChat(d, org, listed, projectsThisRun) {
  const chat = await d.api.getChat(org, listed.uuid);
  const label = `chat "${listed.name ?? listed.uuid}"`;
  const projectUuid = chat.project_uuid ?? listed.project_uuid;
  let projectFailed = null;
  if (projectUuid && !projectsThisRun.has(projectUuid)) {
    projectsThisRun.add(projectUuid);
    projectFailed = await sendProject(d, org, projectUuid);
  }
  const r = await d.bombos.postChat(chat);
  if (r.status === 200) {
    const { stamps = {} } = await d.storage.get(["stamps"]);
    stamps[listed.uuid] = listed.updated_at;
    await d.storage.set({ stamps });
    await standing(d.storage, listed, projectFailed ? "failed" : null, projectFailed);
    await bump(d.storage, r.body?.landed > 0 ? "sent" : "already");
    for (const n of r.body?.not_landed ?? []) {
      await bump(d.storage, "not_landed");
      await appendLog(d.storage, d.now, `${label}: message ${n.message} not landed: ${n.reason}`);
    }
    return;
  }
  if (r.status === 422) {
    const reason = r.body?.detail ?? "refused without a reason";
    await standing(d.storage, listed, "refused", reason);
    await bump(d.storage, "refused");
    await appendLog(d.storage, d.now, `${label} refused by Bombos: ${reason}`);
    return;
  }
  const reason = `Bombos answered HTTP ${r.status}: ${r.body?.detail ?? ""}`;
  await standing(d.storage, listed, "failed", reason);
  await bump(d.storage, "errors");
  await appendLog(d.storage, d.now, `${label}: ${reason}`);
}

// Runs `work`; a claude.ai sign-in, rate-limit or unreachable-Bombos failure
// ends the run with its reason in `status` and the log. Returns false then.
async function guarded(d, work) {
  try {
    await work();
    return true;
  } catch (e) {
    const reason = e instanceof ApiError ? e.message : `Bombos unreachable: ${e.message}`;
    await d.storage.set({ status: reason });
    await appendLog(d.storage, d.now, reason);
    return false;
  }
}

// Per-chat claude.ai errors other than sign-in and rate limit are counted and
// the run moves on to the next chat.
async function sendOne(d, org, listed, projects) {
  try {
    await sendChat(d, org, listed, projects);
  } catch (e) {
    if (!(e instanceof ApiError) || e.kind === "not_signed_in" || e.kind === "rate_limited") throw e;
    await standing(d.storage, listed, "failed", e.message);
    await bump(d.storage, "errors");
    await appendLog(d.storage, d.now, `chat "${listed.name ?? listed.uuid}": ${e.message}`);
  }
}

export async function runLiveCycle(d) {
  const ok = await guarded(d, async () => {
    const org = await orgId(d);
    const chats = await d.api.listChats(org);
    const { stamps = {}, refused = {} } = await d.storage.get(["stamps", "refused"]);
    let { liveSince } = await d.storage.get(["liveSince"]);
    if (!liveSince) {
      liveSince = new Date(d.now()).toISOString();
      await d.storage.set({ liveSince });
    }
    const picked = selectChats(chats, { stamps, refused, liveSince }, d.now(), d.quietMs);
    const projects = new Set();
    for (const [i, c] of picked.entries()) {
      if (i > 0) await d.sleep(d.pauseMs);
      await d.storage.set({ activity: { done: i, total: picked.length, chat: c.name ?? c.uuid } });
      await sendOne(d, org, c, projects);
    }
  });
  await d.storage.set({ activity: null });
  if (ok) await d.storage.set({ status: "ok", lastSync: new Date(d.now()).toISOString() });
}

// The person's selection: chats last changed on or after `since` (a date),
// the newest `max` of them; either may be left out. `uuids` names the chats
// outright (trying refused and failed chats again).
export function pickPast(chats, { since, max, uuids } = {}) {
  let picked = [...chats].sort((a, b) => ts(b.updated_at) - ts(a.updated_at));
  if (uuids) picked = picked.filter((c) => uuids.includes(c.uuid));
  if (since) picked = picked.filter((c) => ts(c.updated_at) >= ts(since));
  if (max > 0) picked = picked.slice(0, max);
  return picked;
}

// Dry run: fetch the selected chats to count turns and characters, ask Bombos
// for its estimate, and send no chat.
export async function countPastChats(d, selection = {}) {
  await d.storage.set({ past: { phase: "counting", fetched: 0 }, pastCancel: false });
  await guarded(d, async () => {
    const org = await orgId(d);
    const chats = pickPast(await d.api.listChats(org), selection);
    let turns = 0;
    let characters = 0;
    for (const [i, c] of chats.entries()) {
      if (i > 0) await d.sleep(d.pauseMs);
      const counted = countChat(await d.api.getChat(org, c.uuid));
      turns += counted.turns;
      characters += counted.characters;
      await d.storage.set({ past: { phase: "counting", fetched: i + 1, total: chats.length, chat: c.name ?? c.uuid } });
    }
    const totals = { chats: chats.length, turns, characters };
    const r = await d.bombos.estimate(totals);
    if (r.status !== 200) throw new Error(`estimate answered HTTP ${r.status}: ${r.body?.detail ?? ""}`);
    const queue = [...chats].sort((a, b) => ts(a.updated_at) - ts(b.updated_at));
    await d.storage.set({ past: { phase: "counted", ...totals, estimate: r.body, queue, sent: 0 } });
  });
}

export async function cancelPastChats(storage) {
  await storage.set({ pastCancel: true });
}

// After the person's click: post the counted chats oldest first, one by one,
// dropping each from the stored queue as it is handled. Called again after a
// restart, it continues with what is left.
export async function sendPastChats(d) {
  const start = (await d.storage.get(["past"])).past;
  if (!start || (start.phase !== "counted" && start.phase !== "sending")) return;
  await d.storage.set({ past: { ...start, phase: "sending" }, pastCancel: false });
  await guarded(d, async () => {
    const org = await orgId(d);
    const projects = new Set();
    for (let first = true; ; first = false) {
      const { past, pastCancel } = await d.storage.get(["past", "pastCancel"]);
      if (pastCancel) {
        await d.storage.set({ past: { ...past, phase: "cancelled" } });
        return;
      }
      if (past.queue.length === 0) {
        await d.storage.set({ past: { ...past, phase: "done" } });
        return;
      }
      if (!first) {
        await d.sleep(d.pauseMs);
        if ((await d.storage.get(["pastCancel"])).pastCancel) continue;
      }
      await d.storage.set({ past: { ...past, chat: past.queue[0].name ?? past.queue[0].uuid } });
      await sendOne(d, org, past.queue[0], projects);
      const now = (await d.storage.get(["past"])).past;
      await d.storage.set({ past: { ...now, queue: now.queue.slice(1), sent: now.sent + 1 } });
    }
  });
}

// Privacy per project (rule 3 of the privacy ADR of 16 November 2026): each project's
// side and the no-project bucket's, as Bombos holds them (the person's setting, else
// public), in Bombos's order, each named by its claude.ai project.
export { NO_PROJECT };

function refusedBy(r) {
  return new Error(`Bombos answered HTTP ${r.status}: ${r.body?.detail ?? ""}`);
}

export async function projectSides(d) {
  const org = await orgId(d);
  const projects = await d.api.listProjects(org);
  const names = new Map(projects.map((p) => [p.uuid, p.name ?? p.uuid]));
  names.set(NO_PROJECT, "Chats outside a project");
  const r = await d.bombos.privacy(projects.map((p) => p.uuid));
  if (r.status !== 200 || !Array.isArray(r.body)) throw refusedBy(r);
  return r.body.map((row) => ({ ...row, name: names.get(row.project) ?? row.project }));
}

export async function setProjectSide(d, project, side) {
  const r = await d.bombos.setPrivacy(project, side);
  if (r.status !== 200) throw refusedBy(r);
  return r.body;
}
