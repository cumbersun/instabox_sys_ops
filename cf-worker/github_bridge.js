// Multi-project GitHub Webhook bridge + backlog/recovery sweep for instabox-keepalive.
//
// Supported built-in routes (checked BEFORE env.TOKEN in worker.js):
//   POST /webhook/github           -> ShipHelm (backwards-compatible GH_* / MULTICA_* env vars)
//   POST /webhook/github/familyup  -> FamilyUp (FAMILYUP_* env vars)
//
// Optional extensibility without code changes:
//   Set EXTRA_WEBHOOK_PROJECTS="proj_a,proj_b" to register /webhook/github/<id>
//   backed by <ID>_GH_WEBHOOK_SECRET, <ID>_MULTICA_WEBHOOK_URL, <ID>_GH_REPO,
//   <ID>_GH_TOKEN, <ID>_INSTABOX_MACHINE, <ID>_TRIGGER_LABEL.

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8" };

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: JSON_HEADERS });
}

function clean(v) {
  return String(v ?? "").trim();
}

export function resolveProjects(env = {}) {
  const projects = [
    {
      id: "shiphelm",
      route: "/webhook/github",
      secret: clean(env.GH_WEBHOOK_SECRET),
      multicaUrl: clean(env.MULTICA_WEBHOOK_URL),
      repo: clean(env.GH_REPO),
      ghToken: clean(env.GH_TOKEN),
      fallbackGhToken: "",
      machine: clean(env.SHIPHELM_INSTABOX_MACHINE),
      triggerLabel: clean(env.GH_TRIGGER_LABEL) || "task-todo",
    },
    {
      id: "familyup",
      route: "/webhook/github/familyup",
      secret: clean(env.FAMILYUP_GH_WEBHOOK_SECRET),
      multicaUrl: clean(env.FAMILYUP_MULTICA_WEBHOOK_URL),
      repo: clean(env.FAMILYUP_GH_REPO),
      ghToken: clean(env.FAMILYUP_GH_TOKEN),
      fallbackGhToken: clean(env.GH_TOKEN),
      machine: clean(env.FAMILYUP_INSTABOX_MACHINE),
      triggerLabel: clean(env.FAMILYUP_TRIGGER_LABEL) || "task-todo",
    },
  ];

  const seen = new Set(projects.map((p) => p.id));
  const extraRaw = clean(env.EXTRA_WEBHOOK_PROJECTS);
  if (extraRaw) {
    for (const piece of extraRaw.split(/[,\s]+/)) {
      const id = piece.trim().toLowerCase();
      if (!id || seen.has(id) || !/^[a-z0-9][a-z0-9_-]*$/.test(id)) continue;
      seen.add(id);
      const prefix = id.toUpperCase().replace(/-/g, "_");
      projects.push({
        id,
        route: `/webhook/github/${id}`,
        secret: clean(env[`${prefix}_GH_WEBHOOK_SECRET`]),
        multicaUrl: clean(env[`${prefix}_MULTICA_WEBHOOK_URL`]),
        repo: clean(env[`${prefix}_GH_REPO`]),
        ghToken: clean(env[`${prefix}_GH_TOKEN`]),
        fallbackGhToken: clean(env.GH_TOKEN),
        machine: clean(env[`${prefix}_INSTABOX_MACHINE`]),
        triggerLabel: clean(env[`${prefix}_TRIGGER_LABEL`]) || "task-todo",
      });
    }
  }

  return projects;
}

export async function signGitHubPayload(secret, rawBody) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const mac = await crypto.subtle.sign("HMAC", key, enc.encode(rawBody));
  return "sha256=" + [...new Uint8Array(mac)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function verifyGitHubSig(secret, rawBody, sigHeader) {
  if (!secret || !sigHeader || !sigHeader.startsWith("sha256=")) return false;
  const expected = await signGitHubPayload(secret, rawBody);
  if (expected.length !== sigHeader.length) return false;
  let diff = 0;
  for (let i = 0; i < expected.length; i++) {
    diff |= expected.charCodeAt(i) ^ sigHeader.charCodeAt(i);
  }
  return diff === 0;
}

export async function routeGitHubWebhook(request, env, c, ctx, deps = {}) {
  const url = new URL(request.url);
  const route = url.pathname.replace(/\/+$/, "") || "/";
  const project = resolveProjects(env).find((p) => p.route === route);
  if (!project) return null;

  const fetchImpl = deps.fetchImpl || fetch;
  const wakeFn = deps.keepalive;

  if (request.method !== "POST") {
    return jsonResponse({ ok: false, error: "Method Not Allowed", project: project.id }, 405);
  }
  if (!project.secret || !project.multicaUrl) {
    return jsonResponse({ ok: false, error: "Webhook bridge not configured", project: project.id }, 503);
  }

  const raw = await request.text();
  const sig = request.headers.get("X-Hub-Signature-256") || "";
  if (!(await verifyGitHubSig(project.secret, raw, sig))) {
    return jsonResponse({ ok: false, error: "Invalid signature", project: project.id }, 401);
  }

  const event = request.headers.get("X-GitHub-Event") || "";
  if (event === "ping") {
    return jsonResponse({ ok: true, pong: true, project: project.id }, 200);
  }

  let payload;
  try {
    payload = JSON.parse(raw);
  } catch {
    return jsonResponse({ ok: false, error: "Invalid JSON", project: project.id }, 400);
  }

  if (event !== "issues" || payload.action !== "labeled" || payload.label?.name !== project.triggerLabel) {
    return jsonResponse(
      { ok: true, ignored: true, project: project.id, event, action: payload.action },
      200,
    );
  }

  const payloadRepo = clean(payload.repository?.full_name);
  if (project.repo && payloadRepo && payloadRepo.toLowerCase() !== project.repo.toLowerCase()) {
    return jsonResponse(
      { ok: true, ignored: true, reason: "repo_mismatch", project: project.id },
      200,
    );
  }

  // Ensure Instabox is awake asynchronously; force cycle=false so a freshly dispatched task
  // never triggers a scheduled suspend/resume rotation mid-dispatch.
  if (typeof wakeFn === "function" && c) {
    const wakeOnlyCfg = {
      ...c,
      accounts: (c.accounts || []).map((a) => ({ ...a, cycle: false })),
    };
    const wakePromise = Promise.resolve()
      .then(() => wakeFn(wakeOnlyCfg))
      .catch((err) => console.error(`webhook wake keepalive err (${project.id}):`, err));
    if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(wakePromise);
  }

  try {
    const res = await fetchImpl(project.multicaUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-GitHub-Event": "issues",
      },
      body: raw,
    });
    const text = await res.text();
    return new Response(text || JSON.stringify({ ok: res.ok, project: project.id }), {
      status: res.status,
      headers: JSON_HEADERS,
    });
  } catch (err) {
    console.error(`forward to multica failed (${project.id}):`, err);
    return jsonResponse({ ok: false, error: "Forward to MultiCA failed", project: project.id }, 502);
  }
}

function didProjectMachineRecover(project, keepaliveOut) {
  const recovered = (keepaliveOut?.machines || []).filter(
    (m) => m.ok && !m.held && (m.cycled || m.resumed),
  );
  if (recovered.length === 0) return false;
  if (!project.machine) return true;

  const targets = project.machine
    .split(/[,\s]+/)
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  if (targets.length === 0) return true;

  return recovered.some((m) => {
    const name = clean(m.machine || m.name).toLowerCase();
    return targets.some((t) => name === t || name.endsWith(`-${t}`));
  });
}

async function fetchOpenTodoIssues(project, fetchImpl) {
  const url = `https://api.github.com/repos/${project.repo}/issues?labels=${encodeURIComponent(
    project.triggerLabel,
  )}&state=open&per_page=10`;
  const baseHeaders = {
    Accept: "application/vnd.github+json",
    "User-Agent": `instabox-keepalive-${project.id}`,
  };

  const token = project.ghToken || project.fallbackGhToken;
  const headers = token ? { ...baseHeaders, Authorization: `Bearer ${token}` } : baseHeaders;
  let res = await fetchImpl(url, { headers });

  // If a project reused the global fallback GH_TOKEN (e.g. a fine-grained PAT scoped only to
  // a private repo) and GitHub rejects it for a public repo, retry once unauthenticated.
  if (!res.ok && !project.ghToken && project.fallbackGhToken && (res.status === 401 || res.status === 403 || res.status === 404)) {
    res = await fetchImpl(url, { headers: baseHeaders });
  }

  if (!res.ok) {
    console.error(`${project.id} backlog check failed:`, res.status);
    return null;
  }

  const items = await res.json();
  if (!Array.isArray(items)) return false;
  return items.some((item) => !item.pull_request);
}

export async function maybeSweepBacklogs(env, keepaliveOut, opts = {}) {
  const fetchImpl = opts.fetchImpl || fetch;
  const now = opts.now instanceof Date ? opts.now : new Date();
  const minute = now.getUTCMinutes();
  const results = [];

  for (const project of resolveProjects(env)) {
    if (!project.multicaUrl || !project.repo) continue;
    try {
      const justRecovered = didProjectMachineRecover(project, keepaliveOut);
      if (!justRecovered && minute % 15 !== 0) continue;

      let shouldTrigger = justRecovered;
      if (!shouldTrigger) {
        const hasBacklog = await fetchOpenTodoIssues(project, fetchImpl);
        shouldTrigger = hasBacklog === true;
      }

      if (!shouldTrigger) {
        results.push({ project: project.id, triggered: false });
        continue;
      }

      const source = justRecovered ? "instabox-recovered" : "backlog-sweep";
      const res = await fetchImpl(project.multicaUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-GitHub-Event": "issues",
        },
        body: JSON.stringify({
          action: "labeled",
          label: { name: project.triggerLabel },
          repository: { full_name: project.repo },
          source,
        }),
      });
      console.log(`${project.id} multica sweep:`, res.status, source);
      results.push({ project: project.id, triggered: true, status: res.status, source });
    } catch (err) {
      console.error(`${project.id} maybeSweepBacklog error:`, err);
      results.push({ project: project.id, triggered: false, error: String(err) });
    }
  }

  return results;
}
