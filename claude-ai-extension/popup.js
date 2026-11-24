// Popup: shows stored state and sends commands to the service worker, which
// does all the work (so closing the popup never stops a run).

import { normalizeBombosUrl } from "./lib/bombos.js";

const $ = (id) => document.getElementById(id);
const send = (msg) => chrome.runtime.sendMessage(msg);
const BUILT_IN = new Set(["127.0.0.1"]);
const LIVE_ALARM = "live-sync";

function note(el, ok, text) {
  el.className = `note ${ok ? "ok" : "bad"}`;
  el.textContent = text;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function ago(iso) {
  if (!iso) return "never";
  const s = Math.round((Date.now() - Date.parse(iso)) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return new Date(iso).toLocaleString();
}

function usd(n) {
  return n === undefined || n === null ? "?" : `$${Number(n).toFixed(2)}`;
}

async function save() {
  let url;
  try {
    url = normalizeBombosUrl($("url").value || "http://127.0.0.1:8765/api");
  } catch {
    note($("testResult"), false, "That is not a URL");
    return false;
  }
  const origin = new URL(url).origin;
  if (!BUILT_IN.has(new URL(url).hostname)) {
    // Must run inside the click: Chrome asks the person for this one origin.
    const granted = await chrome.permissions.request({ origins: [`${origin}/*`] });
    if (!granted) {
      note($("testResult"), false, `No permission to send to ${origin}`);
      return false;
    }
  }
  $("url").value = url;
  const picked = $("org").selectedOptions[0];
  await send({
    type: "save",
    url,
    token: $("token").value.trim(),
    org: $("org").value,
    orgName: $("org").value ? picked?.text : null,
  });
  return true;
}

$("save").onclick = async () => {
  if (await save()) {
    await chrome.storage.local.set({ tested: null });
    note($("testResult"), true, "Saved, not tested yet");
  }
};

$("test").onclick = async () => {
  if (!(await save())) return;
  note($("testResult"), true, "Testing...");
  const r = await send({ type: "test" });
  await chrome.storage.local.set({ tested: { ok: r.ok, text: r.text, at: new Date().toISOString() } });
  note($("testResult"), r.ok, r.text);
  if (r.ok) $("setup").open = false;
};

$("loadOrgs").onclick = async () => {
  const r = await send({ type: "orgs" });
  if (!r.ok) return note($("testResult"), false, r.text);
  const chosen = $("org").value;
  $("org").innerHTML = "";
  for (const o of r.orgs) $("org").add(new Option(o.name ?? o.uuid, o.uuid));
  if (chosen) $("org").value = chosen;
};

$("live").onchange = async () => {
  const r = await send({ type: "live", on: $("live").checked });
  if (!r.ok) note($("testResult"), false, r.text);
};

$("count").onclick = () => send({ type: "count", since: $("since").value, max: $("max").value });
$("send").onclick = async () => {
  const r = await send({ type: "send" });
  if (!r.ok) $("past").replaceChildren(el("div", "note bad", r.text));
};
$("cancel").onclick = () => send({ type: "cancel" });
// Counts and estimates them like any past chats; nothing is sent until "Send".
$("retry").onclick = () => send({ type: "count", uuids: JSON.parse($("retry").dataset.uuids || "[]") });

// Each project's side, read from Bombos when the section is opened; a change is
// written at once and the section reads Bombos again.
async function loadSides() {
  const box = $("sides");
  box.replaceChildren(el("div", "hint", "Reading your projects..."));
  const r = await send({ type: "privacy" });
  if (!r.ok) {
    box.replaceChildren();
    return note($("privacyResult"), false, r.text);
  }
  box.replaceChildren(
    ...r.rows.map((row) => {
      const line = el("label", "row");
      const pick = el("select");
      for (const side of ["public", "private"]) pick.add(new Option(side, side));
      pick.value = row.side;
      pick.onchange = async () => {
        const w = await send({ type: "setPrivacy", project: row.project, side: pick.value });
        if (!w.ok) return note($("privacyResult"), false, w.text);
        note($("privacyResult"), true, `${row.name}: ${pick.value} from now on`);
        await loadSides();
      };
      line.append(el("span", "", row.name), pick);
      return line;
    }),
  );
}
$("privacy").ontoggle = () => {
  if ($("privacy").open) loadSides();
};

function renderConnection(s) {
  const pill = $("conn");
  const [cls, text] = !s.config?.token
    ? ["bad", "Not set up"]
    : s.status && s.status !== "ok"
      ? ["bad", "Stopped"]
      : s.tested?.ok === false
        ? ["bad", "Not connected"]
        : s.tested?.ok
          ? ["ok", "Connected"]
          : ["", "Not tested"];
  pill.className = `pill ${cls}`;
  pill.textContent = text;
}

function line(dot, text, sub) {
  const row = el("div", "line");
  row.append(el("span", `dot ${dot}`), el("span", "", text));
  if (sub) row.append(el("span", "muted", sub));
  return row;
}

function bar(done, total) {
  const b = el("div", "bar");
  const fill = el("i");
  fill.style.width = `${total ? Math.round((100 * done) / total) : 0}%`;
  b.append(fill);
  return b;
}

function renderNow(s, alarm) {
  const box = $("now");
  box.replaceChildren();
  const a = s.activity;
  if (a) {
    box.append(line("working", `Sending ${a.done + 1} of ${a.total}`, `"${a.chat}"`), bar(a.done, a.total));
  } else if (s.status && s.status !== "ok") {
    box.append(line("bad", s.status));
  } else if (!s.config?.liveSync) {
    box.append(line("", "Off", s.lastSync ? `last sync ${ago(s.lastSync)}` : ""));
  } else {
    const next = alarm ? Math.max(0, Math.round((alarm.scheduledTime - Date.now()) / 60000)) : null;
    box.append(line("ok", `Last sync ${ago(s.lastSync)}`, next === null ? "" : `next in ${next} min`));
  }
}

// Sent and already-in count sends; refused and failed count the chats that
// stand refused or failed now, so a chat that lands later drops out.
function renderCounts(c, refused, failed) {
  const tiles = [
    ["nSent", "tSent", c.sent],
    ["nAlready", "tAlready", c.already],
    ["nRefused", "tRefused", Object.keys(refused ?? {}).length],
    ["nErrors", "tErrors", Object.keys(failed ?? {}).length],
  ];
  for (const [num, tile, n] of tiles) {
    $(num).textContent = n ?? 0;
    $(tile).classList.toggle("zero", !n);
  }
}

function renderRefused(refused, failed) {
  const all = [...Object.entries(refused ?? {}), ...Object.entries(failed ?? {})];
  $("refused").replaceChildren(
    ...all.map(([, r]) => {
      const card = el("div", "refused");
      card.append(el("b", "", r.name ?? "chat"), el("span", "", r.reason));
      return card;
    }),
  );
  const retry = $("retry");
  retry.hidden = all.length === 0;
  retry.textContent = `Try these ${all.length} again`;
  retry.dataset.uuids = JSON.stringify(all.map(([uuid]) => uuid));
}

function renderEstimate(past) {
  const e = past.estimate ?? {};
  const est = el("div", "estimate");
  est.append(
    el("div", "usd", usd(e.usd)),
    el("div", "range", `estimated, ${usd(e.low)} to ${usd(e.high)}; judging is ${usd(e.judging_usd)} of it`),
  );
  const facts = el("div", "facts");
  for (const [n, what] of [
    [past.chats, "chats"],
    [past.turns, "turns"],
    [past.characters?.toLocaleString(), "characters"],
  ]) {
    const f = el("span");
    f.append(el("b", "", String(n)), ` ${what}`);
    facts.append(f);
  }
  est.append(facts);
  return est;
}

function renderPast(past) {
  const box = $("past");
  $("send").hidden = true;
  $("cancel").hidden = true;
  $("count").disabled = past?.phase === "counting" || past?.phase === "sending";
  box.replaceChildren();
  if (!past) return;
  if (past.phase === "counting") {
    box.append(
      line("working", `Reading ${past.fetched ?? 0}${past.total ? ` of ${past.total}` : ""} chats`, past.chat ? `"${past.chat}"` : ""),
      bar(past.fetched ?? 0, past.total ?? 0),
      el("div", "hint", "Nothing is sent while counting."),
    );
    return;
  }
  if (past.phase === "sending") {
    box.append(
      line("working", `Sending ${past.sent + 1} of ${past.chats}`, past.chat ? `"${past.chat}"` : ""),
      bar(past.sent, past.chats),
    );
    $("cancel").hidden = false;
    return;
  }
  box.append(renderEstimate(past));
  if (past.phase === "counted") {
    box.append(el("div", "hint", "Nothing has been sent yet."));
    $("send").textContent = `Send these ${past.chats} chats`;
    $("send").hidden = past.chats === 0;
  } else if (past.phase === "cancelled") {
    box.append(line("bad", `Cancelled after ${past.sent} of ${past.chats}`));
    $("send").textContent = `Send the remaining ${past.queue.length}`;
    $("send").hidden = past.queue.length === 0;
  } else if (past.phase === "done") {
    box.append(line("ok", `Done: ${past.sent} chats sent`));
  }
}

async function render() {
  const s = await chrome.storage.local.get([
    "config", "status", "lastSync", "counts", "refused", "failed", "past", "log", "activity", "tested",
  ]);
  const alarm = await chrome.alarms.get(LIVE_ALARM);
  $("live").checked = !!s.config?.liveSync;
  renderConnection(s);
  renderNow(s, alarm);
  renderCounts(s.counts ?? {}, s.refused, s.failed);
  renderRefused(s.refused, s.failed);
  $("retry").disabled = s.past?.phase === "counting" || s.past?.phase === "sending";
  renderPast(s.past);
  $("log").textContent = (s.log ?? []).slice().reverse().join("\n");
}

const initial = await chrome.storage.local.get(["config", "org", "orgName", "tested"]);
$("url").value = initial.config?.url ?? "http://127.0.0.1:8765/api";
$("token").value = initial.config?.token ?? "";
if (initial.org) {
  $("org").add(new Option(initial.orgName ?? initial.org, initial.org));
  $("org").value = initial.org;
  // Saved before the name was kept: ask claude.ai for it. Only the label waits on this; a
  // failure leaves the id showing and "Load organisations" reports why.
  if (!initial.orgName) {
    const r = await send({ type: "orgs" });
    const named = r.ok && r.orgs.find((o) => o.uuid === initial.org)?.name;
    if (named) $("org").selectedOptions[0].text = named;
  }
}
$("setup").open = !initial.config?.token || initial.tested?.ok === false;
await render();
setInterval(render, 1000);
