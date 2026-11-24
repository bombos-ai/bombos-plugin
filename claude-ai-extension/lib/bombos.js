// The Bombos side: the only place anything is sent. Every call goes to the one
// URL the person configured, with their personal token.

// The standalone container publishes on IPv4 only, so localhost becomes 127.0.0.1.
export function normalizeBombosUrl(raw) {
  const u = new URL(raw.trim());
  if (u.hostname.toLowerCase() === "localhost") u.hostname = "127.0.0.1";
  return (u.origin + u.pathname).replace(/\/+$/, "");
}

export const CLIENT = "claude-ai";
export const PROJECT_KIND = "claude-ai-project";
// The key every chat outside a project shares as its privacy source.
export const NO_PROJECT = "no-project";

export function makeBombos({ fetch, url, token }) {
  const base = normalizeBombosUrl(url);

  async function post(path, payload) {
    const r = await fetch(base + path, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify(payload),
    });
    let body = null;
    try {
      body = await r.json();
    } catch {
      body = { detail: `Bombos answered HTTP ${r.status} without JSON` };
    }
    return { status: r.status, body };
  }

  // A claude.ai project, or the no-project bucket, as the privacy source Bombos sets a side on.
  const source = (project) => ({ kind: PROJECT_KIND, key: project });

  return {
    postChat: (chat) => post("/doorway/records", { client: CLIENT, conversation: chat }),
    postProject: (project, docs) => post("/claude-ai/projects", { project, docs }),
    estimate: (totals) => post("/doorway/estimate", totals),
    // Each project's side and the no-project bucket's, first: the person's setting, else public.
    privacy: async (projects) => {
      const r = await post("/doorway/privacy", { sources: [NO_PROJECT, ...projects].map(source) });
      if (r.status !== 200 || !Array.isArray(r.body)) return r;
      return { status: r.status, body: r.body.map(({ key, side, set }) => ({ project: key, side, set })) };
    },
    setPrivacy: (project, side) => post("/doorway/privacy/set", { ...source(project), side }),
  };
}
