// Run with: node --test tools/tampermonkey/
// GitHub and Tampermonkey storage are faked; nothing here touches the network or a browser.
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const core = require("./career_radar_bridge.user.js");

const CASES = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "tests", "fixtures", "protocol_cases.json"), "utf8"));
const FULL = "SeoYeonn05/career-radar";
const CLAUDE = "[CR-CLAUDE-REVIEW]";
const CHATGPT = "[CR-CHATGPT-REVIEW]";
const { QUEUE_KEY, TARGET_KEY, STATE_KEY } = core.keys;
const BASE = Date.parse("2026-12-11T00:00:00Z");
const iso = (minutes) => new Date(Date.parse("2026-12-10T00:00:00Z") + minutes * 60000).toISOString().replace(".000Z", "Z");

function makeStore(initial = {}) {
  const data = new Map(Object.entries(initial).map(([k, v]) => [k, structuredClone(v)]));
  const store = {
    data,
    failSetFor: null,
    get: (k, d) => (data.has(k) ? structuredClone(data.get(k)) : d),
    set(k, v) {
      if (store.failSetFor === k) throw new Error("storage write failed");
      data.set(k, structuredClone(v));
    },
    list: () => [...data.keys()],
    now: () => BASE,
  };
  return store;
}

function makeGithub() {
  const gh = { comments: [], kinds: {}, failPage: null, failKind: false, urls: [], headers: {}, status: null };
  gh.add = (id, issue, body, assoc = "OWNER", kind = "issues") =>
    gh.comments.push({
      id, body, author_association: assoc, created_at: iso(id), user: { login: "owner" },
      html_url: `https://github.com/${FULL}/${kind}/${issue}#issuecomment-${id}`,
    });
  gh.request = async (url) => {
    gh.urls.push(url);
    const u = new URL(url);
    if (gh.status) return { status: gh.status, headers: gh.headers, body: "{}" };
    if (u.pathname.endsWith("/issues/comments")) {
      const page = Number(u.searchParams.get("page"));
      if (gh.failPage === page) return { status: 500, headers: {}, body: "" };
      const sorted = [...gh.comments].sort((a, b) => (a.created_at + a.id < b.created_at + b.id ? 1 : -1));
      return { status: 200, headers: gh.headers, body: JSON.stringify(sorted.slice((page - 1) * 100, page * 100)) };
    }
    const m = u.pathname.match(/\/issues\/(\d+)$/);
    if (gh.failKind) return { status: 500, headers: {}, body: "" };
    return { status: 200, headers: gh.headers, body: JSON.stringify(gh.kinds[m[1]] === "pr" ? { pull_request: {} } : {}) };
  };
  return gh;
}

const monitorFor = (gh, store) => core.createMonitor({ get: store.get, set: store.set, list: store.list, request: gh.request, now: store.now });
const claude = (text = "analysis") => `${CLAUDE}\n\n${text}\n\n<!-- cr-bridge:reply-to=1 -->`;

// ---------- shared protocol fixture ----------

for (const c of CASES.first_line) {
  test(`first line: ${c.name}`, () => {
    const comment = { body: c.body, association: "OWNER" };
    assert.equal(core.isRequest(comment), c.request);
    assert.equal(core.isClaudeReply(comment), c.reply);
  });
}

for (const c of CASES.reply_to) {
  test(`reply-to: ${c.name}`, () => assert.equal(core.replyToId(c.body), c.id));
}

test("untrusted authors are ignored", () => {
  for (const association of ["NONE", "CONTRIBUTOR", "FIRST_TIMER"]) {
    assert.equal(core.isClaudeReply({ body: claude(), association }), false);
  }
  for (const association of ["OWNER", "MEMBER", "COLLABORATOR"]) {
    assert.equal(core.isClaudeReply({ body: claude(), association }), true);
  }
});

// ---------- plain Issue URLs only (fail closed) ----------

test("issue comment URLs are accepted and PR/ambiguous URLs rejected", () => {
  const item = (id, url) => ({ id, body: "x", author_association: "OWNER", created_at: iso(id), user: { login: "o" }, html_url: url });
  const ok = `https://github.com/${FULL}/issues/7#issuecomment-5`;
  const bad = [
    `https://github.com/${FULL}/pull/7#issuecomment-5`,
    `https://github.com/${FULL}/issues/7#issuecomment-99`,
    `https://github.com/${FULL}/issues/7`,
    `https://github.com/${FULL}/issues/7#issuecomment-5x`,
    `https://github.com/${FULL}/issues/7#issuecomment-5/extra`,
    `http://github.com/${FULL}/issues/7#issuecomment-5`,
    "https://github.com/other/repo/issues/7#issuecomment-5",
    `https://github.com/${FULL}/discussions/7#issuecomment-5`,
    "",
  ];
  const result = core.parseRepoComments([item(5, ok), ...bad.map((u) => item(5, u))]);
  assert.deepEqual(result.comments.map((c) => [c.id, c.issue]), [[5, 7]]);
  assert.equal(result.rejected, bad.length);
});

// ---------- scan ----------

function pagesOf(comments, perPage) {
  const sorted = [...comments].sort((a, b) => (a.created_at + a.id < b.created_at + b.id ? 1 : -1));
  return (page) => sorted.slice((page - 1) * perPage, page * perPage);
}

function raw(id, issue = 1) {
  return { id, body: "x", author_association: "OWNER", created_at: iso(id), user: { login: "o" },
    html_url: `https://github.com/${FULL}/issues/${issue}#issuecomment-${id}` };
}

test("baseline scan reads one page; incremental scan stops after passing the cursor", async () => {
  const comments = [10, 20, 30, 40, 50, 60, 70].map((i) => raw(i));
  const fetched = [];
  const fetchPage = async (p) => { fetched.push(p); return pagesOf(comments, 2)(p); };
  const baseline = await core.scanRepo(fetchPage, null, 2);
  assert.deepEqual(fetched, [1]);
  assert.equal(baseline.newest.id, 70);
  fetched.length = 0;
  await core.scanRepo(fetchPage, { createdAt: iso(70), id: 70 }, 2);
  assert.deepEqual(fetched, [1]);
});

test("a comment created between pages causes no gap and no duplicates", async () => {
  const comments = [11, 12, 13, 14, 15, 16].map((i) => raw(i));
  const fetchPage = async (p) => {
    if (p === 2 && !comments.some((c) => c.id === 17)) comments.push(raw(17));
    return pagesOf(comments, 2)(p);
  };
  const first = await core.scanRepo(fetchPage, { createdAt: iso(10), id: 10 }, 2);
  const ids = first.comments.map((c) => c.id).sort((a, b) => a - b);
  assert.deepEqual(ids, [11, 12, 13, 14, 15, 16]);
  assert.equal(first.newest.id, 16);
  const second = await core.scanRepo(fetchPage, first.newest, 2);
  assert.ok(second.comments.some((c) => c.id === 17));
});

test("a failing page or an unreachable cursor throws instead of returning a partial scan", async () => {
  const comments = [11, 12, 13, 14, 15, 16].map((i) => raw(i));
  const failing = async (p) => { if (p === 2) throw new Error("page failed"); return pagesOf(comments, 2)(p); };
  await assert.rejects(core.scanRepo(failing, { createdAt: iso(10), id: 10 }, 2), /page failed/);
  await assert.rejects(core.scanRepo(async (p) => pagesOf(comments, 2)(p), { createdAt: iso(10), id: 10 }, 2, 2), /cursor not advanced/);
});

// ---------- monitor: baseline, new comments, multiple issues, PRs ----------

test("first run baselines existing Claude comments; later ones from any issue are queued", async () => {
  const gh = makeGithub();
  gh.add(10, 1, claude("old one"));
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  assert.deepEqual(await monitor.pollOnce(), { initialized: true, added: 0 });
  assert.equal(store.get(QUEUE_KEY, []).length, 0);
  assert.equal(store.get(STATE_KEY).seen[10].status, "baseline");

  gh.add(20, 3, claude("issue three"));
  gh.add(21, 8, claude("issue eight"));
  gh.add(22, 3, `${CHATGPT}\nnot for us`);
  gh.add(23, 3, "plain comment");
  assert.equal((await monitor.pollOnce()).added, 2);
  const queue = store.get(QUEUE_KEY);
  assert.deepEqual(queue.map((q) => [q.key, q.issue, q.commentId, q.status]), [["3:20", 3, 20, "queued"], ["8:21", 8, 21, "queued"]]);
  assert.equal((await monitor.pollOnce()).added, 0);          // already seen
  assert.equal(store.get(QUEUE_KEY).length, 2);
});

test("requests the repository-wide endpoint newest first", async () => {
  const gh = makeGithub();
  await monitorFor(gh, makeStore()).pollOnce();
  const url = gh.urls[0];
  for (const part of ["/issues/comments", "sort=created", "direction=desc", "per_page=100", "page=1"]) assert.ok(url.includes(part), part);
});

test("PR comments are never queued, by URL or by issue metadata", async () => {
  const gh = makeGithub();
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  gh.add(20, 4, claude(), "OWNER", "pull");          // PR URL
  gh.add(21, 5, claude());                           // issue-looking URL, metadata says PR
  gh.kinds[5] = "pr";
  gh.add(22, 6, claude());
  assert.equal((await monitor.pollOnce()).added, 1);
  assert.deepEqual(store.get(QUEUE_KEY).map((q) => q.issue), [6]);
  assert.equal(store.get(STATE_KEY).seen[21].status, "skipped");
});

test("a failed page or failed metadata lookup changes neither state nor queue", async () => {
  const gh = makeGithub();
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  gh.add(20, 3, claude());
  const snapshot = JSON.stringify([...store.data]);
  gh.failPage = 1;
  await assert.rejects(monitor.pollOnce(), /HTTP 500/);
  gh.failPage = null;
  gh.failKind = true;
  await assert.rejects(monitor.pollOnce(), /HTTP 500/);
  assert.equal(JSON.stringify([...store.data]), snapshot);
  gh.failKind = false;
  assert.equal((await monitor.pollOnce()).added, 1);           // recovered, nothing was lost
});

test("a crash between the queue write and the state write does not duplicate the item", async () => {
  const gh = makeGithub();
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  gh.add(20, 3, claude());
  store.failSetFor = STATE_KEY;
  await assert.rejects(monitor.pollOnce(), /storage write failed/);
  assert.equal(store.get(QUEUE_KEY).length, 1);
  store.failSetFor = null;
  await monitor.pollOnce();
  assert.equal(store.get(QUEUE_KEY).length, 1);
});

// ---------- queue retention ----------

test("more than 100 unsent items are never dropped; only old sent records age out", async () => {
  const gh = makeGithub();
  const unsent = [];
  for (let i = 0; i < 150; i++) {
    const status = ["queued", "sending", "needs_attention"][i % 3];
    unsent.push({ key: `9:${1000 + i}`, issue: 9, commentId: 1000 + i, status });
  }
  const old = { key: "9:1", issue: 9, commentId: 1, status: "sent", sentAt: "2026-10-01T00:00:00.000Z" };
  const recent = { key: "9:2", issue: 9, commentId: 2, status: "sent", sentAt: "2026-12-10T00:00:00.000Z" };
  const store = makeStore({ [QUEUE_KEY]: [old, ...unsent, recent] });
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  gh.add(20, 3, claude());
  await monitor.pollOnce();
  const queue = store.get(QUEUE_KEY);
  assert.equal(queue.filter((q) => q.status !== "sent").length, 151);
  assert.ok(queue.some((q) => q.key === "9:2") && !queue.some((q) => q.key === "9:1"));
});

test("pruneQueue keeps every unsent item regardless of count", () => {
  const items = Array.from({ length: 300 }, (_, i) => ({ key: `1:${i}`, status: i % 2 ? "queued" : "needs_attention" }));
  assert.equal(core.pruneQueue(items, BASE).length, 300);
});

// ---------- v0.1.4 migration ----------

const legacyStore = () => makeStore({
  cr_bridge_issue_5_seen: { 101: "queued", 102: "baseline" },
  cr_bridge_issue_5_initialized: true,
  cr_bridge_issue_6_seen: { 201: "baseline" },
  cr_bridge_issue_6_initialized: true,
  [TARGET_KEY]: "/c/abc-123",
  [QUEUE_KEY]: [
    { key: "5:101", issue: 5, commentId: 101, status: "queued", body: CLAUDE },
    { key: "5:100", issue: 5, commentId: 100, status: "sent", sentAt: "2026-12-10T00:00:00.000Z" },
    { key: "broken", status: "queued", body: "no ids" },
    { key: "5:103", issue: 5, commentId: "103", status: "queued" },
    { key: "5:104", issue: 5, commentId: 104, status: "sending" },
  ],
});

test("migration keeps legacy keys, the ChatGPT target and the queue; unverifiable items need attention", async () => {
  const gh = makeGithub();
  gh.add(101, 5, claude());                       // already queued by v0.1.4
  gh.add(102, 5, claude());                       // seen as baseline by v0.1.4
  gh.add(300, 5, claude());                       // issue 5 was watched; v0.1.4 would have queued it
  gh.add(400, 9, claude());                       // issue never watched: baseline only
  const store = legacyStore();
  const legacyBefore = JSON.stringify(["cr_bridge_issue_5_seen", "cr_bridge_issue_5_initialized", "cr_bridge_issue_6_seen", "cr_bridge_issue_6_initialized"].map((k) => store.get(k)));
  await monitorFor(gh, store).pollOnce();

  assert.equal(JSON.stringify(["cr_bridge_issue_5_seen", "cr_bridge_issue_5_initialized", "cr_bridge_issue_6_seen", "cr_bridge_issue_6_initialized"].map((k) => store.get(k))), legacyBefore);
  assert.equal(store.get(TARGET_KEY), "/c/abc-123");
  const byKey = Object.fromEntries(store.get(QUEUE_KEY).map((q) => [q.key, q]));
  assert.equal(byKey["5:101"].status, "queued");
  assert.equal(byKey["5:100"].status, "sent");
  assert.equal(byKey["5:104"].status, "sending");
  assert.equal(byKey["broken"].status, "needs_attention");
  assert.equal(byKey["5:103"].status, "needs_attention");       // comment id is not a number
  assert.equal(byKey["5:300"].status, "queued");
  assert.equal(byKey["9:400"], undefined);
  const seen = store.get(STATE_KEY).seen;
  assert.equal(seen[101].status, "legacy");
  assert.equal(seen[400].status, "baseline");
});

test("migration is idempotent", async () => {
  const gh = makeGithub();
  gh.add(300, 5, claude());
  const store = legacyStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  const afterFirst = JSON.stringify([...store.data]);
  await monitor.pollOnce();
  await monitor.pollOnce();
  assert.equal(JSON.stringify([...store.data]), afterFirst);
  // a brand-new state (e.g. after clearing only the v2 key) must not re-queue legacy comments either
  store.data.delete(STATE_KEY);
  await monitorFor(gh, store).pollOnce();
  assert.equal(store.get(QUEUE_KEY).filter((q) => q.key === "5:101").length, 1);
  assert.equal(store.get(QUEUE_KEY).filter((q) => q.key === "5:300").length, 1);
});

// ---------- rate limit, backoff, polling interval ----------

test("default polling is 120 seconds and stretches when the remaining budget is low", () => {
  assert.equal(core.computeDelayMs({ nowMs: BASE }), 120000);
  const resetIn30Min = BASE / 1000 + 1800;
  const healthy = core.computeDelayMs({ nowMs: BASE, rate: { remaining: 50, reset: resetIn30Min } });
  const tight = core.computeDelayMs({ nowMs: BASE, rate: { remaining: 12, reset: resetIn30Min } });
  const empty = core.computeDelayMs({ nowMs: BASE, rate: { remaining: 3, reset: resetIn30Min } });
  assert.equal(healthy, 120000);
  assert.ok(tight > 120000 && empty >= 1800 * 1000);
});

test("403/429 honour Retry-After or the reset time; other errors back off exponentially", () => {
  const resetIn10Min = BASE / 1000 + 600;
  assert.ok(core.computeDelayMs({ nowMs: BASE, error: { status: 429, retryAfterSec: 300 }, failures: 1 }) >= 300000);
  assert.ok(core.computeDelayMs({ nowMs: BASE, error: { status: 403 }, rate: { remaining: 0, reset: resetIn10Min }, failures: 1 }) >= 600000);
  const d1 = core.computeDelayMs({ nowMs: BASE, error: {}, failures: 1 });
  const d3 = core.computeDelayMs({ nowMs: BASE, error: {}, failures: 3 });
  assert.ok(d3 > d1);
  assert.ok(core.computeDelayMs({ nowMs: BASE, error: {}, failures: 30 }) <= 3600000);
});

test("rate-limit headers are remembered and a 403 carries Retry-After", async () => {
  const gh = makeGithub();
  gh.headers = { "x-ratelimit-remaining": "42", "x-ratelimit-reset": "1799999999" };
  const monitor = monitorFor(gh, makeStore());
  await monitor.pollOnce();
  assert.deepEqual(monitor.rate, { remaining: 42, reset: 1799999999 });
  gh.status = 403;
  gh.headers = { "retry-after": "90", "x-ratelimit-remaining": "0", "x-ratelimit-reset": "1799999999" };
  await assert.rejects(monitor.pollOnce(), (e) => e.status === 403 && e.retryAfterSec === 90);
});

// ---------- one tab ----------

test("only one tab holds the monitor lease at a time, and an expired lease can be taken", () => {
  let now = BASE;
  const store = makeStore();
  const monitor = core.createMonitor({ get: store.get, set: store.set, list: store.list, request: async () => ({}), now: () => now });
  assert.equal(monitor.holdsLease("tab-a", 1000), true);
  assert.equal(monitor.holdsLease("tab-b", 1000), false);
  assert.equal(monitor.holdsLease("tab-a", 1000), true);
  now += 5000;
  assert.equal(monitor.holdsLease("tab-b", 1000), true);
});
