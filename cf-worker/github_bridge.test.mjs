import test from "node:test";
import assert from "node:assert/strict";

import {
  resolveProjects,
  signGitHubPayload,
  verifyGitHubSig,
  routeGitHubWebhook,
  maybeSweepBacklogs,
} from "./github_bridge.js";
import worker from "./worker.js";

function makeBaseEnv(overrides = {}) {
  return {
    TOKEN: "admin-secret",
    GH_REPO: "cumbersun/shiphelm",
    GH_WEBHOOK_SECRET: "shiphelm-secret",
    MULTICA_WEBHOOK_URL: "https://multica.example/hooks/shiphelm",
    GH_TOKEN: "ghp_shiphelm_only",
    SHIPHELM_INSTABOX_MACHINE: "mydev",
    FAMILYUP_GH_REPO: "cumbersun/familyup",
    FAMILYUP_GH_WEBHOOK_SECRET: "familyup-secret",
    FAMILYUP_MULTICA_WEBHOOK_URL: "https://multica.example/hooks/familyup",
    FAMILYUP_INSTABOX_MACHINE: "dev-child",
    ...overrides,
  };
}

async function makeSignedRequest(url, bodyObj, secret, event = "issues", method = "POST") {
  const raw = typeof bodyObj === "string" ? bodyObj : JSON.stringify(bodyObj);
  const sig = secret ? await signGitHubPayload(secret, raw) : "";
  const headers = { "Content-Type": "application/json" };
  if (event) headers["X-GitHub-Event"] = event;
  if (sig) headers["X-Hub-Signature-256"] = sig;
  return new Request(url, { method, headers, body: method === "GET" ? undefined : raw });
}

test("verifyGitHubSig accepts valid HMAC and rejects tampered/missing signatures", async () => {
  const raw = JSON.stringify({ action: "labeled", label: { name: "task-todo" } });
  const sig = await signGitHubPayload("top-secret", raw);
  assert.equal(await verifyGitHubSig("top-secret", raw, sig), true);
  assert.equal(await verifyGitHubSig("wrong-secret", raw, sig), false);
  assert.equal(await verifyGitHubSig("top-secret", raw + " ", sig), false);
  assert.equal(await verifyGitHubSig("top-secret", raw, ""), false);
  assert.equal(await verifyGitHubSig("top-secret", raw, "md5=deadbeef"), false);
});

test("routeGitHubWebhook returns null for non-webhook paths so TOKEN auth applies", async () => {
  const env = makeBaseEnv();
  const req = new Request("https://worker.example/status", { method: "GET" });
  const res = await routeGitHubWebhook(req, env, { accounts: [] }, null);
  assert.equal(res, null);

  // End-to-end through worker.fetch: /status without token -> 401
  const workerRes = await worker.fetch(req, env, { waitUntil() {} });
  assert.equal(workerRes.status, 401);
});

test("routeGitHubWebhook enforces method, config, and signature on familyup route", async () => {
  const env = makeBaseEnv();

  const getRes = await routeGitHubWebhook(
    new Request("https://worker.example/webhook/github/familyup", { method: "GET" }),
    env,
    { accounts: [] },
    null,
  );
  assert.equal(getRes.status, 405);

  const unconfiguredRes = await routeGitHubWebhook(
    new Request("https://worker.example/webhook/github/familyup", { method: "POST", body: "{}" }),
    makeBaseEnv({ FAMILYUP_GH_WEBHOOK_SECRET: "" }),
    { accounts: [] },
    null,
  );
  assert.equal(unconfiguredRes.status, 503);

  const badSigRes = await routeGitHubWebhook(
    new Request("https://worker.example/webhook/github/familyup", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-GitHub-Event": "issues" },
      body: JSON.stringify({ action: "labeled" }),
    }),
    env,
    { accounts: [] },
    null,
  );
  assert.equal(badSigRes.status, 401);
  assert.equal((await badSigRes.json()).project, "familyup");
});

test("routeGitHubWebhook handles ping and ignores non-task-todo or mismatched repo", async () => {
  const env = makeBaseEnv();
  let forwarded = 0;
  const deps = {
    fetchImpl: async () => {
      forwarded++;
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    },
  };

  const pingReq = await makeSignedRequest(
    "https://worker.example/webhook/github/familyup",
    { zen: "Keep it logically awesome." },
    env.FAMILYUP_GH_WEBHOOK_SECRET,
    "ping",
  );
  const pingRes = await routeGitHubWebhook(pingReq, env, { accounts: [] }, null, deps);
  assert.equal(pingRes.status, 200);
  assert.deepEqual(await pingRes.json(), { ok: true, pong: true, project: "familyup" });

  const otherLabelReq = await makeSignedRequest(
    "https://worker.example/webhook/github/familyup",
    { action: "labeled", label: { name: "task-plan" }, repository: { full_name: "cumbersun/familyup" } },
    env.FAMILYUP_GH_WEBHOOK_SECRET,
  );
  const otherLabelRes = await routeGitHubWebhook(otherLabelReq, env, { accounts: [] }, null, deps);
  assert.equal(otherLabelRes.status, 200);
  assert.equal((await otherLabelRes.json()).ignored, true);

  const wrongRepoReq = await makeSignedRequest(
    "https://worker.example/webhook/github/familyup",
    { action: "labeled", label: { name: "task-todo" }, repository: { full_name: "cumbersun/shiphelm" } },
    env.FAMILYUP_GH_WEBHOOK_SECRET,
  );
  const wrongRepoRes = await routeGitHubWebhook(wrongRepoReq, env, { accounts: [] }, null, deps);
  assert.equal(wrongRepoRes.status, 200);
  assert.equal((await wrongRepoRes.json()).reason, "repo_mismatch");

  assert.equal(forwarded, 0);
});

test("routeGitHubWebhook forwards valid task-todo to project MultiCA and wakes with cycle=false", async () => {
  const env = makeBaseEnv();
  const payload = {
    action: "labeled",
    label: { name: "task-todo" },
    issue: { number: 88 },
    repository: { full_name: "cumbersun/familyup" },
  };
  const req = await makeSignedRequest(
    "https://worker.example/webhook/github/familyup",
    payload,
    env.FAMILYUP_GH_WEBHOOK_SECRET,
  );

  const wakeCalls = [];
  const waitPromises = [];
  const forwardCalls = [];
  const ctx = { waitUntil: (p) => waitPromises.push(p) };
  const c = { accounts: [{ account: 1, key: "k1", cycle: true }] };

  const res = await routeGitHubWebhook(req, env, c, ctx, {
    keepalive: async (wakeCfg) => {
      wakeCalls.push(wakeCfg);
      return { ok: true };
    },
    fetchImpl: async (url, init) => {
      forwardCalls.push({ url, init });
      return new Response(JSON.stringify({ triggered: true }), { status: 202 });
    },
  });

  await Promise.all(waitPromises);
  assert.equal(res.status, 202);
  assert.equal(forwardCalls.length, 1);
  assert.equal(forwardCalls[0].url, env.FAMILYUP_MULTICA_WEBHOOK_URL);
  assert.equal(forwardCalls[0].init.headers["X-GitHub-Event"], "issues");
  assert.equal(wakeCalls.length, 1);
  assert.equal(wakeCalls[0].accounts[0].cycle, false);
  // Original config must not be mutated
  assert.equal(c.accounts[0].cycle, true);
});

test("EXTRA_WEBHOOK_PROJECTS dynamically registers additional project routes", async () => {
  const env = makeBaseEnv({
    EXTRA_WEBHOOK_PROJECTS: "acme-app",
    ACME_APP_GH_WEBHOOK_SECRET: "acme-secret",
    ACME_APP_MULTICA_WEBHOOK_URL: "https://multica.example/hooks/acme",
    ACME_APP_GH_REPO: "cumbersun/acme-app",
  });
  const projects = resolveProjects(env);
  const acme = projects.find((p) => p.id === "acme-app");
  assert.ok(acme);
  assert.equal(acme.route, "/webhook/github/acme-app");

  const req = await makeSignedRequest(
    "https://worker.example/webhook/github/acme-app",
    { zen: "ok" },
    "acme-secret",
    "ping",
  );
  const res = await routeGitHubWebhook(req, env, { accounts: [] }, null);
  assert.equal(res.status, 200);
  assert.equal((await res.json()).project, "acme-app");
});

test("maybeSweepBacklogs scopes recovery per machine and falls back to unauth on public repo", async () => {
  const env = makeBaseEnv();
  const calls = [];

  // Only dev-child recovered at minute 07 (not a 15-min boundary) -> only familyup should trigger
  const recoveryResults = await maybeSweepBacklogs(
    env,
    {
      ok: true,
      machines: [
        { machine: "instabox-dev-child", ok: true, held: false, resumed: true },
        { machine: "instabox-mydev", ok: true, held: true, cycled: true },
      ],
    },
    {
      now: new Date("2027-01-01T02:07:00Z"),
      fetchImpl: async (url, init) => {
        calls.push({ url, init });
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      },
    },
  );

  assert.equal(recoveryResults.length, 1);
  assert.equal(recoveryResults[0].project, "familyup");
  assert.equal(recoveryResults[0].source, "instabox-recovered");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, env.FAMILYUP_MULTICA_WEBHOOK_URL);

  // At minute 15, both repos are checked; familyup retries unauth if fallback GH_TOKEN returns 403,
  // and PRs labeled task-todo are ignored while real issues trigger sweep.
  const sweepCalls = [];
  const sweepResults = await maybeSweepBacklogs(
    env,
    { ok: true, machines: [] },
    {
      now: new Date("2027-01-01T02:15:00Z"),
      fetchImpl: async (url, init) => {
        sweepCalls.push({ url, auth: init.headers?.Authorization || "" });
        if (url.includes("repos/cumbersun/shiphelm/issues")) {
          // Only a PR has task-todo -> should NOT trigger shiphelm
          return new Response(JSON.stringify([{ number: 9, pull_request: {} }]), { status: 200 });
        }
        if (url.includes("repos/cumbersun/familyup/issues")) {
          if (init.headers?.Authorization) {
            return new Response("forbidden", { status: 403 });
          }
          return new Response(JSON.stringify([{ number: 88 }]), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      },
    },
  );

  const shiphelmRes = sweepResults.find((r) => r.project === "shiphelm");
  const familyupRes = sweepResults.find((r) => r.project === "familyup");
  assert.equal(shiphelmRes.triggered, false);
  assert.equal(familyupRes.triggered, true);
  assert.equal(familyupRes.source, "backlog-sweep");
  assert.equal(
    sweepCalls.filter((c) => c.url.includes("repos/cumbersun/familyup/issues")).length,
    2,
  );
});
