import assert from "node:assert/strict";
import { after, before, describe, test } from "node:test";

import { decorate, isInternalAddress, sourceOf } from "../src/app.ts";
import { AuthFailureLimiter } from "../src/ratelimit.ts";
import { auth, event, getJson, iso, post, postJson, startServer, type TestServer } from "./helpers.ts";

let s: TestServer;
before(async () => { s = await startServer(); });
after(async () => { await s.close(); });

// Each test uses its own run so tests do not depend on order.
let counter = 0;
const fresh = () => {
  counter += 1;
  return { run: `run_t${counter}`, id: (n: number) => `evt_t${counter}_${n}` };
};
const send = (run: string, items: any[]) =>
  postJson(s.base, "/v1/events", { project_id: "coven", run_id: run, events: items });
const ev = (run: string, id: string, kind = "tool_call", extra: any = {}) => event(id, kind, { run_id: run, ...extra });

test("health needs no token", async () => {
  const r = await getJson(s.base, "/healthz", {});
  assert.equal(r.status, 200);
  assert.equal(r.body.ok, true);
});

describe("ingest", () => {
  test("is idempotent by event_id", async () => {
    const t = fresh();
    const first = (await send(t.run, [ev(t.run, t.id(1))])).body;
    const second = (await send(t.run, [ev(t.run, t.id(1))])).body;
    assert.deepEqual([first.accepted, first.duplicates], [1, 0]);
    assert.deepEqual([second.accepted, second.duplicates], [0, 1]);
  });

  test("redacts content before storing", async () => {
    const t = fresh();
    await send(t.run, [ev(t.run, t.id(1))]);
    const stored = (await getJson(s.base, `/v1/runs/${t.run}`)).body.events[0];
    assert.equal(stored.payload.path, "~/a.py");
    assert.equal("content" in stored.payload, false);
  });

  test("invalid events are rejected per event, not fatal", async () => {
    const t = fresh();
    const bad = ev(t.run, t.id(2));
    delete bad.type;
    const r = (await send(t.run, [ev(t.run, t.id(1)), bad])).body;
    assert.equal(r.accepted, 1);
    assert.equal(r.rejected[0].event_id, t.id(2));
    assert.ok(r.rejected[0].problems.includes("missing type"));
  });

  test("unknown event types are rejected per event", async () => {
    const t = fresh();
    const r = (await send(t.run, [ev(t.run, t.id(1)), ev(t.run, t.id(2), "not_a_type")])).body;
    assert.equal(r.accepted, 1);
    assert.equal(r.rejected[0].event_id, t.id(2));
  });

  test("the batch envelope must match the events", async () => {
    const t = fresh();
    const r = (await send(t.run, [ev(t.run, t.id(1), "tool_call", { project_id: "someone-else" })])).body;
    assert.equal(r.accepted, 0);
    assert.match(r.rejected[0].problems[0], /envelope/);
  });

  test("an oversized batch is rejected with 413", async () => {
    const t = fresh();
    const big = ev(t.run, t.id(1), "tool_call", { payload: { note: "x".repeat(260 * 1024) } });
    assert.equal((await send(t.run, [big])).status, 413);
  });

  test("malformed bodies are 422, not 500", async () => {
    const response = await fetch(s.base + "/v1/events", { method: "POST", headers: { ...auth(), "Content-Type": "application/json" }, body: "{not json" });
    assert.equal(response.status, 422);
    assert.equal((await postJson(s.base, "/v1/events", { run_id: "r", events: [] })).status, 422);
    assert.equal((await postJson(s.base, "/v1/events", { project_id: "p", run_id: "r", events: "no" })).status, 422);
    assert.equal((await postJson(s.base, "/v1/events", { project_id: "p", run_id: "r", events: [1] })).status, 422);
    assert.equal((await postJson(s.base, "/v1/events", { project_id: "p".repeat(129), run_id: "r", events: [] })).status, 422);
  });

  test("more than 500 events is 422", async () => {
    const items = Array.from({ length: 501 }, (_, i) => ({ event_id: `e${i}` }));
    assert.equal((await postJson(s.base, "/v1/events", { project_id: "p", run_id: "r", events: items })).status, 422);
  });

  test("received_at is cloud-owned and client flags are stripped", async () => {
    const t = fresh();
    await send(t.run, [ev(t.run, t.id(1), "run_started", {
      ts: "2020-01-01T00:00:00.000Z", received_at: "1999-01-01T00:00:00.000Z", counted: true, valid: true, payload: {},
    })]);
    const stored = (await getJson(s.base, `/v1/runs/${t.run}`)).body.events[0];
    assert.ok(stored.received_at > "2020-01-01");
    assert.equal("counted" in stored, false);
    assert.equal("valid" in stored, false);
  });

  test("missing ts, source and payload are defaulted", async () => {
    const t = fresh();
    const e = ev(t.run, t.id(1), "run_started");
    delete e.ts; delete e.source; delete e.payload;
    assert.equal((await send(t.run, [e])).body.accepted, 1);
    const stored = (await getJson(s.base, `/v1/runs/${t.run}`)).body.events[0];
    assert.equal(stored.source, "relay");
    assert.deepEqual(stored.payload, {});
    assert.ok(stored.ts);
  });
});

describe("auth", () => {
  test("read endpoints need a bearer token", async () => {
    assert.equal((await getJson(s.base, "/v1/projects", {})).status, 401);
    assert.equal((await getJson(s.base, "/v1/projects", auth("wrong"))).status, 401);
    assert.equal((await getJson(s.base, "/v1/projects")).status, 200);
  });

  test("the query-string token works only on the event stream", async () => {
    assert.equal((await getJson(s.base, "/v1/projects?token=dev", {})).status, 401);
    assert.equal((await fetch(s.base + "/v1/stream")).status, 401);
    const response = await fetch(s.base + "/v1/stream?token=dev");
    assert.equal(response.status, 200);
    assert.match(response.headers.get("content-type")!, /text\/event-stream/);
    await response.body!.cancel();
  });

  test("ingest and read tokens are separate scopes", async () => {
    const scoped = await startServer({ env: { COVEN_INGEST_TOKEN: "ing", COVEN_READ_TOKEN: "rd" } });
    try {
      const body = { project_id: "p", run_id: "r", events: [] };
      assert.equal((await postJson(scoped.base, "/v1/events", body, auth("rd"))).status, 401);
      assert.equal((await postJson(scoped.base, "/v1/events", body, auth("ing"))).status, 200);
      assert.equal((await getJson(scoped.base, "/v1/projects", auth("ing"))).status, 401);
      assert.equal((await getJson(scoped.base, "/v1/projects", auth("rd"))).status, 200);
      assert.equal((await getJson(scoped.base, "/v1/projects", auth("dev"))).status, 401); // dev token is off once real tokens exist
    } finally { await scoped.close(); }
  });

  test("COVEN_TOKENS grants both scopes", async () => {
    const shared = await startServer({ env: { COVEN_TOKENS: "a, b" } });
    try {
      assert.equal((await getJson(shared.base, "/v1/projects", auth("b"))).status, 200);
      assert.equal((await postJson(shared.base, "/v1/events", { project_id: "p", run_id: "r" }, auth("a"))).status, 200);
    } finally { await shared.close(); }
  });

  test("a token of a different length is rejected without throwing", async () => {
    assert.equal((await getJson(s.base, "/v1/projects", auth("d"))).status, 401);
    assert.equal((await getJson(s.base, "/v1/projects", { Authorization: "Bearer " })).status, 401);
  });
});

describe("read models", () => {
  test("aggregate credits per run and project", async () => {
    const t = fresh();
    await send(t.run, [ev(t.run, t.id(1)), ev(t.run, t.id(2), "tool_call", { seq: 2, usage: { credits: 0.25, usage_source: "kiro-credits" } })]);
    const run = (await getJson(s.base, `/v1/runs/${t.run}`)).body.run;
    assert.equal(run.events, 2);
    assert.equal(run.credits, 0.75);
    const listed = (await getJson(s.base, "/v1/runs")).body.runs.find((r: any) => r.run_id === t.run);
    assert.equal(listed.credits, 0.75);
    const project = (await getJson(s.base, "/v1/projects")).body.projects.find((p: any) => p.project_id === "coven");
    assert.ok(project.credits >= 0.75);
    assert.ok(project.runs_detail.some((r: any) => r.run_id === t.run && r.health));
  });

  test("a run filtered by project", async () => {
    const t = fresh();
    await send(t.run, [ev(t.run, t.id(1))]);
    const none = (await getJson(s.base, "/v1/runs?project_id=nobody")).body.runs;
    assert.deepEqual(none, []);
  });

  test("heartbeat needs a known run and makes it LIVE", async () => {
    const t = fresh();
    const missing = await postJson(s.base, "/v1/heartbeat", { project_id: "coven", run_id: "run_unknown" });
    assert.equal(missing.status, 404);
    await send(t.run, [ev(t.run, t.id(1))]);
    const ok = await postJson(s.base, "/v1/heartbeat", { project_id: "coven", run_id: t.run, stage: "IMPLEMENT", task_id: "T-02" });
    assert.equal(ok.status, 200);
    const run = (await getJson(s.base, `/v1/runs/${t.run}`)).body.run;
    assert.equal(run.health, "LIVE");
    assert.equal(run.task_id, "T-02");
    assert.ok(run.last_heartbeat_at);
  });

  test("finished runs do not look live", async () => {
    const t = fresh();
    await send(t.run, [ev(t.run, t.id(1), "run_finished")]);
    assert.equal((await getJson(s.base, `/v1/runs/${t.run}`)).body.run.health, "FINISHED");
  });

  test("unknown runs are 404", async () => {
    assert.equal((await getJson(s.base, "/v1/runs/run_missing")).status, 404);
    assert.equal((await getJson(s.base, "/v1/runs/run_missing/events")).status, 404);
  });

  test("a deviation can be dismissed", async () => {
    const t = fresh();
    await send(t.run, [ev(t.run, t.id(1), "spec_deviation", {
      payload: { task_id: "T-09", expected: ["web/index.html"], observed: "server/src/app.ts", severity: "possible" },
    })]);
    assert.equal((await postJson(s.base, `/v1/events/${t.id(1)}/dismiss`, {})).status, 200);
    const events = (await getJson(s.base, `/v1/runs/${t.run}/events`)).body.events;
    assert.equal(events[0].dismissed, true);
    assert.equal((await postJson(s.base, "/v1/events/evt_missing/dismiss", {})).status, 404);
  });

  test("unknown API paths are 404 JSON", async () => {
    const r = await getJson(s.base, "/v1/nope");
    assert.equal(r.status, 404);
    assert.equal(r.body.detail, "Not Found");
  });
});

test("health follows missed heartbeats", () => {
  const now = Date.now() / 1000;
  const base = { run_id: "run_1", status: "running" };
  const at = (secondsAgo: number) => iso(new Date((now - secondsAgo) * 1000));
  const health = (run: any) => decorate(run, now).health;
  assert.equal(health({ ...base, last_heartbeat_at: at(0) }), "LIVE");
  assert.equal(health({ ...base, last_heartbeat_at: at(20) }), "STALE");
  assert.equal(health({ ...base, last_heartbeat_at: at(90) }), "DISCONNECTED");
  assert.equal(health(base), "DISCONNECTED");
  assert.equal(health({ run_id: "r", status: "finished", last_event_at: at(0) }), "FINISHED");
  assert.equal(decorate({ ...base, last_heartbeat_at: at(12.34) }, now).age_seconds, 12.3);
});

describe("live stream", () => {
  test("fans out events and dismissals to a connected browser", async () => {
    const t = fresh();
    const response = await fetch(s.base + "/v1/stream", { headers: auth() });
    const reader = response.body!.getReader();
    const decoder = new TextDecoder();
    let seen = "";
    const readUntil = async (needle: string) => {
      const deadline = Date.now() + 3000;
      while (!seen.includes(needle) && Date.now() < deadline) {
        const { value, done } = await Promise.race([
          reader.read(),
          new Promise<any>((resolve) => setTimeout(() => resolve({ done: true }), 3000)),
        ]);
        if (done) break;
        seen += decoder.decode(value);
      }
    };
    await readUntil(": connected");
    await send(t.run, [ev(t.run, t.id(1))]);
    await readUntil(t.id(1));
    await postJson(s.base, `/v1/events/${t.id(1)}/dismiss`, {});
    await readUntil("event: dismiss");
    await reader.cancel();

    assert.match(seen, /event: event\ndata: .*"kind":"event"/);
    assert.ok(seen.includes(t.id(1)));
    assert.match(seen, /event: dismiss\ndata: \{"kind":"dismiss","event_id":"evt_t\d+_1"\}/);
  });
});

describe("static dashboard", () => {
  test("serves files, blocks path traversal, sets security headers", async () => {
    const { mkdtemp, writeFile } = await import("node:fs/promises");
    const { tmpdir } = await import("node:os");
    const { join } = await import("node:path");
    const dir = await mkdtemp(join(tmpdir(), "coven-web-"));
    await writeFile(join(dir, "index.html"), "<html>ok</html>");
    await writeFile(join(tmpdir(), "coven-secret.txt"), "secret");
    const web = await startServer({ webDir: dir });
    try {
      const home = await fetch(web.base + "/");
      assert.equal(home.status, 200);
      assert.equal(await home.text(), "<html>ok</html>");
      assert.match(home.headers.get("content-security-policy")!, /default-src 'self'/);
      assert.equal(home.headers.get("x-content-type-options"), "nosniff");
      assert.equal((await fetch(web.base + "/index.html")).status, 200);
      assert.equal((await fetch(web.base + "/missing.js")).status, 404);
      const raw = await new Promise<string>((resolve) => {
        import("node:net").then(({ connect }) => {
          const url = new URL(web.base);
          const socket = connect(Number(url.port), url.hostname, () => socket.write("GET /../coven-secret.txt HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"));
          let data = ""; socket.on("data", (d) => (data += d)); socket.on("close", () => resolve(data));
        });
      });
      assert.match(raw, /^HTTP\/1.1 404/);
      assert.ok(!raw.includes("secret\n") && !raw.endsWith("secret"));
      assert.equal((await fetch(web.base + "/%2e%2e/coven-secret.txt")).status, 404);
      // URL parsing normalises the cases above before our check runs; an encoded slash is
      // what actually reaches the traversal guard, so test that one explicitly.
      const encoded = await fetch(web.base + "/..%2fcoven-secret.txt");
      assert.equal(encoded.status, 404);
      assert.ok(!(await encoded.text()).includes("secret"));
    } finally { await web.close(); }
  });
});

// ------------------------------------------------------------------ refused sign-ins are capped

test("the limiter allows 20 refusals a minute per source, then says how long to wait, and forgets them", () => {
  const limiter = new AuthFailureLimiter(20, 60_000);
  for (let i = 0; i < 20; i++) limiter.fail("1.2.3.4", 1000 + i);
  assert.equal(limiter.retryAfter("1.2.3.4", 1100), 0, "20 is allowed");
  limiter.fail("1.2.3.4", 1100);
  assert.equal(limiter.retryAfter("1.2.3.4", 1200), 60, "the 21st blocks until the first leaves the window");
  assert.equal(limiter.retryAfter("5.6.7.8", 1200), 0, "another source is not affected");
  assert.equal(limiter.retryAfter("1.2.3.4", 60_999), 1, "a moment before the oldest failure expires");
  assert.equal(limiter.retryAfter("1.2.3.4", 61_000), 0, "and free again once it has");
  assert.equal(new AuthFailureLimiter(0).retryAfter("x"), 0);
  const off = new AuthFailureLimiter(0);
  for (let i = 0; i < 100; i++) off.fail("x");
  assert.equal(off.retryAfter("x"), 0, "a limit of 0 turns it off");
});

test("the source is the socket's address, or X-Forwarded-For only from a proxy on this machine or network", () => {
  assert.equal(sourceOf("203.0.113.5", "198.51.100.9"), "203.0.113.5", "a client cannot pick its own address");
  assert.equal(sourceOf("::ffff:172.18.0.3", "198.51.100.9, 10.0.0.1"), "198.51.100.9", "Caddy in the compose network names the client");
  assert.equal(sourceOf("127.0.0.1", undefined), "127.0.0.1");
  assert.equal(sourceOf(undefined, undefined), "unknown");
  for (const internal of ["127.0.0.1", "10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.1.1", "::1", "fd00::1", "::ffff:10.0.0.1"]) assert.ok(isInternalAddress(internal), internal);
  for (const external of ["8.8.8.8", "172.32.0.1", "192.169.0.1", "2001:db8::1", ""]) assert.ok(!isInternalAddress(external), external);
});

test("over HTTP: more than 20 refused tokens a minute from one address get 429 with Retry-After; others and the dashboard are unaffected", async () => {
  const web = await startServer({ env: { COVEN_TOKENS: "good" } });
  try {
    const as = (ip: string, token: string) => fetch(web.base + "/v1/projects", { headers: { Authorization: `Bearer ${token}`, "X-Forwarded-For": ip } });
    for (let i = 0; i < 20; i++) assert.equal((await as("203.0.113.9", "wrong")).status, 401);
    assert.equal((await as("203.0.113.9", "wrong")).status, 401, "the 21st is still answered, and counted");
    const blocked = await as("203.0.113.9", "wrong");
    assert.equal(blocked.status, 429);
    assert.ok(Number(blocked.headers.get("retry-after")) >= 1 && Number(blocked.headers.get("retry-after")) <= 60);
    assert.equal(blocked.headers.get("x-content-type-options"), "nosniff");
    assert.equal((await as("203.0.113.9", "good")).status, 429, "even a right token waits: the cap is on the source");
    assert.equal((await as("203.0.113.10", "good")).status, 200, "another address is fine");
    assert.equal((await fetch(web.base + "/healthz", { headers: { "X-Forwarded-For": "203.0.113.9" } })).status, 200, "health needs no token and is not capped");
  } finally { await web.close(); }
});

test("COVEN_AUTH_FAIL_LIMIT sets the cap and 0 turns it off", async () => {
  const strict = await startServer({ env: { COVEN_TOKENS: "good", COVEN_AUTH_FAIL_LIMIT: "2" } });
  const off = await startServer({ env: { COVEN_TOKENS: "good", COVEN_AUTH_FAIL_LIMIT: "0" } });
  try {
    const statuses = async (base: string, n: number) => { const out = []; for (let i = 0; i < n; i++) out.push((await fetch(base + "/v1/projects", { headers: { Authorization: "Bearer wrong" } })).status); return out; };
    assert.deepEqual(await statuses(strict.base, 5), [401, 401, 401, 429, 429]);
    assert.deepEqual(new Set(await statuses(off.base, 30)), new Set([401]));
  } finally { await strict.close(); await off.close(); }
});

test("a client-supplied source header is replaced, not believed", async () => {
  const web = await startServer({ env: { COVEN_TOKENS: "good", COVEN_AUTH_FAIL_LIMIT: "1" } });
  try {
    const bad = (spoof: string) => fetch(web.base + "/v1/projects", { headers: { Authorization: "Bearer wrong", "X-Coven-Source": spoof, "CF-Connecting-IP": spoof } });
    assert.equal((await bad("a")).status, 401);
    assert.equal((await bad("b")).status, 401);
    assert.equal((await bad("c")).status, 429, "the same socket, whatever names it claims");
  } finally { await web.close(); }
});

test("the proxy config does not gzip the live stream and sets HSTS", async () => {
  const { readFileSync } = await import("node:fs");
  const caddy = readFileSync(new URL("../../infra/lightsail/Caddyfile", import.meta.url), "utf8");
  assert.match(caddy, /@compressible not path \/v1\/stream/);
  assert.match(caddy, /encode @compressible gzip/);
  assert.doesNotMatch(caddy, /^\s*encode gzip/m);
  assert.match(caddy, /Strict-Transport-Security "max-age=\d+"/);
  assert.match(caddy, /flush_interval -1/);
});

// ------------------------------------------------------------------ GET /v1/stats

test("/v1/stats: 401 without a token, and with a read token the five gauges", async () => {
  assert.equal((await getJson(s.base, "/v1/stats", {})).status, 401);
  const { run, id } = fresh();
  await send(run, [ev(run, id(1)), ev(run, id(2))]);
  const stats = await getJson(s.base, "/v1/stats");
  assert.equal(stats.status, 200);
  assert.deepEqual(Object.keys(stats.body).sort(), ["events_count", "heap_used_mb", "rss_mb", "runs_count", "sse_clients"]);
  assert.ok(stats.body.events_count >= 2 && stats.body.runs_count >= 1);
  assert.equal(stats.body.sse_clients, 0);
  assert.ok(stats.body.heap_used_mb > 0 && stats.body.rss_mb >= stats.body.heap_used_mb, "memory in MB, from the process");
});

test("/v1/stats counts live stream clients, takes the read scope only, and is closed to a project-limited token", async () => {
  const web = await startServer({ env: { COVEN_READ_TOKEN: "reader", COVEN_INGEST_TOKEN: "relay", COVEN_PROJECT_TOKENS: "narrow=only-this" , COVEN_TOKENS: "narrow" } });
  try {
    assert.equal((await getJson(web.base, "/v1/stats", auth("relay"))).status, 401, "an ingest token is not a reader");
    assert.equal((await getJson(web.base, "/v1/stats", auth("narrow"))).status, 403, "a token limited to some projects sees no server-wide numbers");
    const controller = new AbortController();
    const stream = await fetch(`${web.base}/v1/stream`, { headers: auth("reader"), signal: controller.signal });
    assert.equal(stream.status, 200);
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.equal((await getJson(web.base, "/v1/stats", auth("reader"))).body.sse_clients, 1);
    controller.abort();
    await new Promise((resolve) => setTimeout(resolve, 200));
    assert.equal((await getJson(web.base, "/v1/stats", auth("reader"))).body.sse_clients, 0, "gone when the browser leaves");
  } finally { await web.close(); }
});

test("/v1/stats gives null memory figures where the runtime has no process.memoryUsage (a Worker)", async () => {
  const { createHandler } = await import("../src/handler.ts");
  const { MemoryStore } = await import("../src/store.ts");
  const handle = createHandler({ store: new MemoryStore(), env: { COVEN_TOKENS: "t" } });
  const real = (globalThis as any).process;
  (globalThis as any).process = undefined; // as in a Worker, where no `process` global exists
  try {
    const response = (await handle(new Request("http://x/v1/stats", { headers: { Authorization: "Bearer t" } })))!;
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.deepEqual([body.heap_used_mb, body.rss_mb, body.events_count], [null, null, 0]);
  } finally { (globalThis as any).process = real; }
});

describe("hand-merge of an accepted branch that no branch_report lists", () => {
  const H = "h_0000beef";
  test("refused when fresh with its host online or merged; allowed when stale; the accept is unchanged", async () => {
    const t = fresh();
    const task = `hm#${counter}`, branch = `coven/hm-${counter}`;
    const act = () => postJson(s.base, "/v1/board/branch", { project_id: "coven", branch, action: "merge", author: "duy" }, auth());
    const accepts = () => (s.store as any).board.accepts.get("coven");
    await send(t.run, [ev(t.run, t.id(1), "host_online", { member: "wsl", payload: { agents: ["elf"], slots: 1, running: [], host_id: H } })]);
    await send(t.run, [ev(t.run, t.id(2), "task_status", { payload: { task, state: "submitted", agent: "green-witch", branch, branch_host: H, host_id: H } })]);
    assert.equal((await act()).status, 409, "no accept yet");
    const made = await postJson(s.base, "/v1/board/accept", { project_id: "coven", task, decision: "accept", author: "duy" }, auth());
    assert.equal(made.status, 201);
    const requestId = accepts().get(task).request_id;
    assert.equal((await act()).status, 409, "requested under 15 minutes with its host online");
    const before = Object.keys((s.store as any).events ? Object.fromEntries((s.store as any).events) : {}).length;
    // stale, host online: allowed
    accepts().get(task).ts = new Date(Date.now() - 16 * 60 * 1000).toISOString();
    const ok = await act();
    assert.deepEqual([ok.status, ok.body.host_id], [201, H]);
    assert.equal(accepts().get(task).request_id, requestId, "no new task_accept");
    assert.equal((s.store as any).events.size, before + 1, "one event: the branch_action");
    // merging or held, fresh, host online: refused (it would race the host's merge)
    for (const state of ["merging", "held"]) {
      Object.assign(accepts().get(task), { merge_state: state, ts: new Date().toISOString() });
      assert.equal((await act()).status, 409, `${state} and fresh with its host online`);
    }
    // merged: refused even when stale
    accepts().get(task).ts = new Date(Date.now() - 16 * 60 * 1000).toISOString();
    accepts().get(task).merge_state = "merged";
    assert.equal((await act()).status, 409);
    // fresh but its host is gone: allowed
    Object.assign(accepts().get(task), { merge_state: "requested", ts: new Date().toISOString() });
    (s.store as any).board.hosts.get("coven").forEach((h: any) => { if (h.host_id === H) h.last_seen = new Date(Date.now() - 3600_000).toISOString(); });
    assert.equal((await act()).status, 201);
    assert.equal(accepts().get(task).request_id, requestId);
  });
});
