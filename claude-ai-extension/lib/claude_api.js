// Every claude.ai internal API path lives here. The API is undocumented: each
// answer's shape is checked before it is used, and a wrong shape is an error.
// `fetchJson(url) -> {status, retryAfter, body}` is injected, so the transport
// (service worker vs. a claude.ai tab) is one swappable function.

export const CLAUDE_ORIGIN = "https://claude.ai";
const PAGE = 50;
const MAX_TRIES = 3;
const FIRST_BACKOFF_MS = 5000;

export class ApiError extends Error {
  constructor(kind, message) {
    super(message);
    this.kind = kind; // "not_signed_in" | "rate_limited" | "shape" | "http"
  }
}

const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const hasUuid = (v) => isObj(v) && typeof v.uuid === "string";

function expect(ok, what) {
  if (!ok) throw new ApiError("shape", `claude.ai answered ${what} in an unknown shape`);
}

export function makeClaudeApi({ fetchJson, sleep }) {
  let queue = Promise.resolve();

  // One request at a time: every call waits for the previous one to finish.
  function get(path) {
    const run = queue.then(() => getWithBackoff(path));
    queue = run.catch(() => {});
    return run;
  }

  async function getWithBackoff(path) {
    for (let attempt = 1; ; attempt++) {
      const r = await fetchJson(CLAUDE_ORIGIN + path);
      if (r.status === 200) return r.body;
      if (r.status === 401 || r.status === 403) throw new ApiError("not_signed_in", "not signed in to claude.ai");
      if (r.status !== 429) throw new ApiError("http", `claude.ai answered HTTP ${r.status} for ${path}`);
      if (attempt >= MAX_TRIES) throw new ApiError("rate_limited", `claude.ai rate limit (HTTP 429) after ${MAX_TRIES} tries; waiting for the next cycle`);
      const seconds = Number(r.retryAfter);
      await sleep(r.retryAfter != null && Number.isFinite(seconds) ? seconds * 1000 : FIRST_BACKOFF_MS * 2 ** (attempt - 1));
    }
  }

  return {
    async listOrgs() {
      const body = await get("/api/organizations");
      expect(Array.isArray(body) && body.length > 0 && body.every(hasUuid), "the organisation list");
      return body;
    },

    // Pagination is untested against the real server: request pages until one
    // is empty, short, or repeats a chat already seen (parameters ignored).
    async listChats(org) {
      const seen = new Map();
      for (let offset = 0; ; offset += PAGE) {
        const page = await get(`/api/organizations/${org}/chat_conversations?limit=${PAGE}&offset=${offset}`);
        expect(Array.isArray(page) && page.every((c) => hasUuid(c) && typeof c.updated_at === "string"), "the chat list");
        if (page.length === 0) break;
        let fresh = 0;
        for (const c of page) if (!seen.has(c.uuid)) { seen.set(c.uuid, c); fresh++; }
        if (fresh === 0 || page.length < PAGE) break;
      }
      return [...seen.values()];
    },

    async getChat(org, chat) {
      const body = await get(`/api/organizations/${org}/chat_conversations/${chat}?tree=True&rendering_mode=messages&render_all_tools=true`);
      expect(hasUuid(body) && Array.isArray(body.chat_messages), "a chat");
      return body;
    },

    // The path is not checked against the real server yet, as the chat list's paging is not.
    async listProjects(org) {
      const body = await get(`/api/organizations/${org}/projects`);
      expect(Array.isArray(body) && body.every(hasUuid), "the project list");
      return body;
    },

    async getProject(org, project) {
      const body = await get(`/api/organizations/${org}/projects/${project}`);
      expect(hasUuid(body), "a project");
      return body;
    },

    async getProjectDocs(org, project) {
      const body = await get(`/api/organizations/${org}/projects/${project}/docs`);
      expect(Array.isArray(body) && body.every((d) => isObj(d) && typeof d.file_name === "string"), "project knowledge files");
      return body;
    },
  };
}

// Turns and characters for the estimate: person and assistant text blocks plus
// attachment text claude.ai already extracted. Tool and thinking blocks do not count.
export function countChat(chat) {
  let characters = 0;
  for (const m of chat.chat_messages) {
    for (const b of m.content ?? []) if (b?.type === "text" && typeof b.text === "string") characters += b.text.length;
    for (const a of m.attachments ?? []) if (typeof a?.extracted_content === "string") characters += a.extracted_content.length;
  }
  return { turns: chat.chat_messages.length, characters };
}
