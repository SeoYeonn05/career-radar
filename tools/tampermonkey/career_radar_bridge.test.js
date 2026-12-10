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
const { INBOX_KEY, OUTBOX_KEY, TARGET_KEY, STATE_KEY } = core.keys;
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

const inboxOf = (store) => store.get(INBOX_KEY, []);
const outboxOf = (store) => store.get(OUTBOX_KEY, {});
// What the receiver would see: every inbox item with its delivery status ("queued" = no record).
const statusMap = (store) => {
  const outbox = outboxOf(store);
  return Object.fromEntries(inboxOf(store).map((i) => [i.key, outbox[i.key] ? outbox[i.key].status : "queued"]));
};

test("first run baselines existing Claude comments; later ones from any issue are queued", async () => {
  const gh = makeGithub();
  gh.add(10, 1, claude("old one"));
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  assert.deepEqual(await monitor.pollOnce(), { initialized: true, added: 0 });
  assert.equal(inboxOf(store).length, 0);
  assert.equal(store.get(STATE_KEY).seen[10].status, "baseline");

  gh.add(20, 3, claude("issue three"));
  gh.add(21, 8, claude("issue eight"));
  gh.add(22, 3, `${CHATGPT}\nnot for us`);
  gh.add(23, 3, "plain comment");
  assert.equal((await monitor.pollOnce()).added, 2);
  assert.deepEqual(inboxOf(store).map((q) => [q.key, q.issue, q.commentId]), [["3:20", 3, 20], ["8:21", 8, 21]]);
  assert.deepEqual(statusMap(store), { "3:20": "queued", "8:21": "queued" });
  assert.equal((await monitor.pollOnce()).added, 0);          // already seen
  assert.equal(inboxOf(store).length, 2);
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
  assert.deepEqual(inboxOf(store).map((q) => q.issue), [6]);
  assert.equal(store.get(STATE_KEY).seen[21].status, "skipped");
});

test("a failed page or failed metadata lookup changes neither state nor inbox", async () => {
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

test("a crash between the inbox write and the state write does not duplicate the item", async () => {
  const gh = makeGithub();
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  gh.add(20, 3, claude());
  store.failSetFor = STATE_KEY;
  await assert.rejects(monitor.pollOnce(), /storage write failed/);
  assert.equal(inboxOf(store).length, 1);
  store.failSetFor = null;
  await monitor.pollOnce();
  assert.equal(inboxOf(store).length, 1);
});

// ---------- the two tabs never write the same key (the lost-update bug) ----------

test("a comment found by the monitor while the receiver is delivering another is not lost", async () => {
  const gh = makeGithub();
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  gh.add(20, 3, claude("A"));
  await monitor.pollOnce();                                     // inbox: A
  assert.equal(core.claim(store, "3:20", "receiver", "2026-12-11T00:00:00Z"), true);
  gh.add(21, 3, claude("B"));
  await monitor.pollOnce();                                     // monitor adds B while A is "sending"
  assert.equal(core.finishDelivery(store, "3:20", "receiver", "sent", { sentAt: "2026-12-11T00:00:05Z" }), true);
  assert.deepEqual(statusMap(store), { "3:20": "sent", "3:21": "queued" });
});

test("the monitor never writes the outbox and the receiver never writes the inbox", async () => {
  const gh = makeGithub();
  const store = makeStore({ [core.keys.LEGACY_QUEUE_KEY]: [{ key: "3:19", issue: 3, commentId: 19, status: "sent", sentAt: "2026-12-10T00:00:00.000Z" }] });
  await monitorFor(gh, store).pollOnce();
  gh.add(20, 3, claude());
  const outboxBefore = JSON.stringify(store.data.get(OUTBOX_KEY));
  await monitorFor(gh, store).pollOnce();
  assert.equal(JSON.stringify(store.data.get(OUTBOX_KEY)), outboxBefore);

  const inboxBefore = JSON.stringify(store.data.get(INBOX_KEY));
  core.migrateOutbox(store);
  core.claim(store, "3:20", "r", "2026-12-11T00:00:00Z");
  core.finishDelivery(store, "3:20", "r", "sent", { sentAt: "2026-12-11T00:00:01Z" });
  core.reapStale(store, BASE);
  store.set(OUTBOX_KEY, core.pruneOutbox(outboxOf(store), inboxOf(store), BASE));
  assert.equal(JSON.stringify(store.data.get(INBOX_KEY)), inboxBefore);
});

// ---------- no unsent comment is lost, none is sent twice ----------

test("an item is delivered exactly once even with two receivers draining the same inbox", () => {
  const items = [1, 2, 3, 4].map((n) => ({ key: `3:${n}`, issue: 3, commentId: n, createdAt: iso(n) }));
  const store = makeStore({ [INBOX_KEY]: items });
  const sent = [];
  const tabs = ["tab-a", "tab-b"];
  for (let turn = 0; turn < 12; turn++) {
    const tab = tabs[turn % 2];
    const item = core.nextQueued(inboxOf(store), outboxOf(store));
    if (!item) break;
    if (core.claim(store, item.key, tab, "2026-12-11T00:00:00Z")) {
      sent.push(item.key);
      core.finishDelivery(store, item.key, tab, "sent", { sentAt: "2026-12-11T00:00:01Z" });
    }
  }
  assert.deepEqual(sent, ["3:1", "3:2", "3:3", "3:4"]);
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store)), null);
});

test("a claim that loses the race backs off, and only the owner can finish", () => {
  const items = [{ key: "3:1", issue: 3, commentId: 1, createdAt: iso(1) }];
  const store = makeStore({ [INBOX_KEY]: items });
  const realSet = store.set;
  store.set = (k, v) => {                       // tab-a overwrites right after tab-b's write
    realSet(k, v);
    if (k === OUTBOX_KEY && v["3:1"] && v["3:1"].owner === "tab-b") realSet(k, { "3:1": { status: "sending", owner: "tab-a" } });
  };
  assert.equal(core.claim(store, "3:1", "tab-b", "2026-12-11T00:00:00Z"), false);
  assert.equal(core.finishDelivery(store, "3:1", "tab-b", "sent"), false);
  assert.equal(outboxOf(store)["3:1"].owner, "tab-a");
  assert.equal(core.claim(store, "3:1", "tab-c", "2026-12-11T00:00:00Z"), false);   // already taken
});

test("a stale sending record becomes needs_attention and is never queued again", () => {
  const items = [1, 2].map((n) => ({ key: `3:${n}`, issue: 3, commentId: n, createdAt: iso(n) }));
  const store = makeStore({
    [INBOX_KEY]: items,
    [OUTBOX_KEY]: {
      "3:1": { status: "sending", owner: "dead-tab", attemptedAt: "2026-12-10T23:00:00Z" },
      "3:2": { status: "sending", owner: "live-tab", attemptedAt: "2026-12-10T23:58:00Z" },
    },
  });
  assert.equal(core.reapStale(store, BASE), 1);
  assert.equal(outboxOf(store)["3:1"].status, "needs_attention");
  assert.equal(outboxOf(store)["3:2"].status, "sending");
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store)), null);
});

test("more than 100 undelivered items are never dropped; only old delivered ones age out", async () => {
  const gh = makeGithub();
  const inbox = [];
  const outbox = {};
  for (let i = 0; i < 150; i++) {
    const key = `9:${1000 + i}`;
    inbox.push({ key, issue: 9, commentId: 1000 + i, createdAt: iso(i) });
    if (i % 3 === 1) outbox[key] = { status: "sending", owner: "x", attemptedAt: "2026-12-10T23:59:00Z" };
    if (i % 3 === 2) outbox[key] = { status: "needs_attention", note: "check" };
  }
  inbox.push({ key: "9:1", issue: 9, commentId: 1, createdAt: iso(1) }, { key: "9:2", issue: 9, commentId: 2, createdAt: iso(2) });
  outbox["9:1"] = { status: "sent", sentAt: "2026-10-01T00:00:00.000Z" };    // old: may age out
  outbox["9:2"] = { status: "sent", sentAt: "2026-12-10T00:00:00.000Z" };    // recent: kept
  const store = makeStore({ [INBOX_KEY]: inbox, [OUTBOX_KEY]: outbox });
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  gh.add(20, 3, claude());
  await monitor.pollOnce();
  const keys = inboxOf(store).map((i) => i.key);
  assert.equal(keys.filter((k) => k.startsWith("9:1") && k !== "9:1").length, 150);
  assert.ok(keys.includes("9:2") && !keys.includes("9:1") && keys.includes("3:20"));
  // the receiver drops an outbox record only after its inbox entry is gone
  const pruned = core.pruneOutbox(outbox, inbox, BASE);
  assert.ok(pruned["9:1"], "old sent record is kept while the inbox still has the item");
  assert.equal(core.pruneOutbox(outbox, inbox.filter((i) => i.key !== "9:1"), BASE)["9:1"], undefined);
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store)).key, "9:1000");   // oldest undelivered goes first
  assert.equal(statusMap(store)["3:20"], "queued");
});

// ---------- v0.1.x queue migration ----------

const LEGACY_QUEUE = [
  { key: "5:101", issue: 5, commentId: 101, status: "queued", body: CLAUDE, createdAt: iso(101), url: "u101" },
  { key: "5:100", issue: 5, commentId: 100, status: "sent", sentAt: "2026-12-10T00:00:00.000Z", createdAt: iso(100) },
  { key: "broken", status: "queued", body: "no ids" },
  { key: "5:103", issue: 5, commentId: "103", status: "queued" },
  { key: "5:104", issue: 5, commentId: 104, status: "sending", attemptedAt: "2026-12-10T23:59:00.000Z", createdAt: iso(104) },
  { key: "5:105", issue: 5, commentId: 105, status: "needs_attention", note: "manual check", createdAt: iso(105) },
];

const legacyStore = () => makeStore({
  cr_bridge_issue_5_seen: { 101: "queued", 102: "baseline" },
  cr_bridge_issue_5_initialized: true,
  cr_bridge_issue_6_seen: { 201: "baseline" },
  cr_bridge_issue_6_initialized: true,
  [TARGET_KEY]: "/c/abc-123",
  [core.keys.LEGACY_QUEUE_KEY]: LEGACY_QUEUE,
});

const LEGACY_KEYS = ["cr_bridge_issue_5_seen", "cr_bridge_issue_5_initialized", "cr_bridge_issue_6_seen", "cr_bridge_issue_6_initialized", core.keys.LEGACY_QUEUE_KEY, TARGET_KEY];

async function migrateBothSides(store, gh, receiverFirst) {
  const monitor = monitorFor(gh, store);
  if (receiverFirst) core.migrateOutbox(store);
  await monitor.pollOnce();
  core.migrateOutbox(store);
}

for (const receiverFirst of [false, true]) {
  test(`v0.1.x queue migrates without loss (${receiverFirst ? "receiver" : "monitor"} tab first)`, async () => {
    const gh = makeGithub();
    gh.add(101, 5, claude());                       // already queued by v0.1.x
    gh.add(300, 5, claude());                       // issue 5 was watched; v0.1.x would have queued it
    gh.add(400, 9, claude());                       // issue never watched: baseline only
    const store = legacyStore();
    const before = JSON.stringify(LEGACY_KEYS.map((k) => store.get(k)));
    await migrateBothSides(store, gh, receiverFirst);

    assert.equal(JSON.stringify(LEGACY_KEYS.map((k) => store.get(k))), before);   // old keys and target untouched
    assert.equal(store.get(TARGET_KEY), "/c/abc-123");
    const inbox = Object.fromEntries(inboxOf(store).map((i) => [i.key, i]));
    assert.deepEqual(Object.keys(inbox).sort(), ["5:100", "5:101", "5:104", "5:105", "5:300"]);
    assert.equal(inbox["5:101"].body, CLAUDE);
    assert.equal(inbox["9:400"], undefined);
    assert.deepEqual(statusMap(store), { "5:101": "queued", "5:100": "sent", "5:104": "sending", "5:105": "needs_attention", "5:300": "queued" });
    // unverifiable items are kept visible as needs_attention, never sent
    const unverified = Object.entries(outboxOf(store)).filter(([k]) => k.startsWith("legacy-unverified:"));
    assert.equal(unverified.length, 2);
    assert.ok(unverified.every(([, r]) => r.status === "needs_attention" && r.legacyItem));
    const summary = core.summarize(inboxOf(store), outboxOf(store));
    assert.deepEqual([summary.queued, summary.sending, summary.sent, summary.needs_attention], [2, 1, 1, 3]);
    assert.equal(store.get(STATE_KEY).seen[101].status, "legacy");
    assert.equal(store.get(STATE_KEY).seen[400].status, "baseline");
    assert.deepEqual([core.nextQueued(inboxOf(store), outboxOf(store)).key], ["5:101"]);
  });
}

test("migration is idempotent", async () => {
  const gh = makeGithub();
  gh.add(300, 5, claude());
  const store = legacyStore();
  await migrateBothSides(store, gh, false);
  const afterFirst = JSON.stringify([...store.data]);
  await migrateBothSides(store, gh, false);
  await migrateBothSides(store, gh, true);
  assert.equal(JSON.stringify([...store.data]), afterFirst);
  // even if only the v2 state is lost, legacy comments are not queued a second time
  store.data.delete(STATE_KEY);
  store.data.delete(core.keys.MIGRATED_INBOX_KEY);
  await monitorFor(gh, store).pollOnce();
  assert.equal(inboxOf(store).filter((q) => q.key === "5:101").length, 1);
  assert.equal(inboxOf(store).filter((q) => q.key === "5:300").length, 1);
});

test("a 150-item v0.1.x queue loses nothing in migration", async () => {
  const legacy = Array.from({ length: 150 }, (_, i) => ({
    key: `7:${500 + i}`, issue: 7, commentId: 500 + i, createdAt: iso(i), status: ["queued", "needs_attention", "sending"][i % 3],
    attemptedAt: "2026-12-10T23:59:00.000Z",
  }));
  const store = makeStore({ [core.keys.LEGACY_QUEUE_KEY]: legacy });
  await migrateBothSides(store, makeGithub(), false);
  assert.equal(inboxOf(store).length, 150);
  const summary = core.summarize(inboxOf(store), outboxOf(store));
  assert.deepEqual([summary.queued, summary.sending, summary.needs_attention], [50, 50, 50]);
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

// ---------- read-only queue preview ----------

function deepFreeze(value) {
  if (value && typeof value === "object" && !Object.isFrozen(value)) {
    Object.freeze(value);
    Object.values(value).forEach(deepFreeze);
  }
  return value;
}

const previewItem = (n, over = {}) => ({
  key: `3:${n}`, repo: FULL, issue: 3, commentId: n, author: "owner", createdAt: iso(n),
  url: `https://github.com/${FULL}/issues/3#issuecomment-${n}`, body: `body ${n}`, ...over,
});

test("preview joins inbox and outbox into the real status of every item, oldest first", () => {
  const inbox = [previewItem(4), previewItem(1), previewItem(2), previewItem(3)];
  const outbox = {
    "3:2": { status: "sending", owner: "r" },
    "3:3": { status: "sent", sentAt: "2026-12-10T12:00:00Z" },
    "3:4": { status: "needs_attention", note: "check the chat" },
  };
  const rows = core.buildPreview(inbox, outbox, []);
  assert.deepEqual(rows.map((r) => [r.commentId, r.status, r.statusLabel]), [
    [1, "queued", "전달 대기"], [2, "sending", "처리 중"], [3, "sent", "전송 완료"], [4, "needs_attention", "확인 필요"],
  ]);
  const first = rows[0];
  assert.equal(first.issue, 3);
  assert.equal(first.author, "owner");
  assert.equal(first.createdAt, iso(1));
  assert.equal(first.url, `https://github.com/${FULL}/issues/3#issuecomment-1`);
  assert.equal(first.body, "body 1");
  assert.equal(rows[3].note, "check the chat");
});

const legacyPreviewQueue = () => [
  { key: "5:101", issue: 5, commentId: 101, author: "owner", status: "queued", body: "legacy waiting", createdAt: iso(101), url: `https://github.com/${FULL}/issues/5#issuecomment-101` },
  { key: "5:100", issue: 5, commentId: 100, author: "owner", status: "sent", sentAt: "2026-12-10T00:00:00.000Z", body: "legacy sent", createdAt: iso(100), url: `https://github.com/${FULL}/issues/5#issuecomment-100` },
  { key: "broken", status: "queued", body: "no ids" },
  { key: "5:104", issue: 5, commentId: 104, author: "owner", status: "sending", attemptedAt: "2026-12-10T23:59:00.000Z", body: "mid-send", createdAt: iso(104) },
];

const shape = (rows) => rows.map((r) => [r.key, r.status, r.body, r.author, r.issue]);

test("old v0.1.x items are shown before migration and the same list is shown after it", async () => {
  const gh = makeGithub();
  const store = makeStore({ [core.keys.LEGACY_QUEUE_KEY]: legacyPreviewQueue() });
  const before = core.previewFromStore(store);
  assert.deepEqual(before.map((r) => r.status).sort(), ["needs_attention", "queued", "sending", "sent"]);
  assert.equal(before.filter((r) => r.source === "legacy").length, 4);
  assert.ok(before.find((r) => r.key === "5:101").body === "legacy waiting");

  await monitorFor(gh, store).pollOnce();               // monitor tab migrates content
  const afterMonitor = core.previewFromStore(store);
  core.migrateOutbox(store);                             // receiver tab migrates status
  const afterBoth = core.previewFromStore(store);
  const byKey = (rows) => Object.fromEntries(rows.map((r) => [r.key, r.status]));
  assert.deepEqual(byKey(afterMonitor), byKey(before));
  assert.deepEqual(byKey(afterBoth), byKey(before));
  assert.equal(afterBoth.length, before.length);          // no duplicates after migration
  assert.deepEqual(shape(afterBoth).filter((r) => r[0] !== "legacy-unverified:2:broken"), shape(before).filter((r) => r[0] !== "legacy-unverified:2:broken"));
});

test("unverifiable migrated items stay visible as needs_attention", () => {
  const store = makeStore({ [core.keys.LEGACY_QUEUE_KEY]: legacyPreviewQueue() });
  core.migrateOutbox(store);
  const rows = core.previewFromStore(store);
  const unverified = rows.filter((r) => r.key.startsWith("legacy-unverified:"));
  assert.equal(unverified.length, 1);
  assert.equal(unverified[0].status, "needs_attention");
  assert.ok(unverified[0].note.length > 0);
  assert.equal(unverified[0].issue, null);
  assert.equal(unverified[0].author, "알 수 없음");
});

test("preview never mutates its inputs", () => {
  const inbox = deepFreeze([previewItem(1), previewItem(2)]);
  const outbox = deepFreeze({ "3:2": { status: "sent", sentAt: "2026-12-10T00:00:00Z" }, orphan: { status: "needs_attention", legacyItem: { issue: 9 } } });
  const legacy = deepFreeze(legacyPreviewQueue());
  const rows = core.buildPreview(inbox, outbox, legacy);      // strict mode throws on any write to frozen data
  assert.ok(rows.length >= 5);
});

test("preview reads storage without ever writing, claiming or migrating", () => {
  const raw = {
    [core.keys.INBOX_KEY]: [previewItem(1), previewItem(2)],
    [core.keys.OUTBOX_KEY]: { "3:2": { status: "sending", owner: "r", attemptedAt: "2026-12-10T00:00:00Z" } },
    [core.keys.LEGACY_QUEUE_KEY]: legacyPreviewQueue(),
    [TARGET_KEY]: "/c/selected",
  };
  const snapshot = JSON.stringify(raw);
  const store = {
    reads: [],
    get(k, d) { this.reads.push(k); return k in raw ? structuredClone(raw[k]) : d; },
    set() { throw new Error("preview must not write"); },
  };
  const rows = core.previewFromStore(store);
  assert.ok(rows.length > 0);
  assert.ok(store.reads.every((k) => [core.keys.INBOX_KEY, core.keys.OUTBOX_KEY, core.keys.LEGACY_QUEUE_KEY].includes(k)));
  assert.equal(JSON.stringify(raw), snapshot);
  // the item the receiver would send next is still unclaimed and still queued
  assert.equal(core.nextQueued(raw[core.keys.INBOX_KEY], raw[core.keys.OUTBOX_KEY]).key, "3:1");
});

test("only GitHub links are rendered as links", () => {
  assert.equal(core.safeCommentUrl(`https://github.com/${FULL}/issues/3#issuecomment-1`), `https://github.com/${FULL}/issues/3#issuecomment-1`);
  for (const bad of ["javascript:alert(1)", "http://github.com/x", "https://evil.example/https://github.com/", "//github.com/x", "", null, undefined, 5]) {
    assert.equal(core.safeCommentUrl(bad), null);
  }
  const rows = core.buildPreview([previewItem(1, { url: "javascript:alert(1)" })], {}, []);
  assert.equal(rows[0].url, null);
});

test("an unknown stored status is shown as needs_attention, never as queued", () => {
  const rows = core.buildPreview([previewItem(1)], { "3:1": { status: "weird" } }, []);
  assert.equal(rows[0].status, "needs_attention");
});

test("outbox-only records (inbox entry already pruned) are still listed", () => {
  const rows = core.buildPreview([], { "3:9": { status: "sent", sentAt: "2026-12-10T00:00:00Z" } }, []);
  assert.deepEqual(rows.map((r) => [r.key, r.status]), [["3:9", "sent"]]);
});

test("the preview UI code path has no write, claim or migration calls", () => {
  const source = fs.readFileSync(path.join(__dirname, "career_radar_bridge.user.js"), "utf8");
  const start = source.indexOf("// ---- preview UI start");
  const end = source.indexOf("// ---- preview UI end ----");
  assert.ok(start > 0 && end > start, "preview markers present");
  const block = source.slice(start, end);
  for (const forbidden of ["GM_setValue", ".set(", "claim(", "finishDelivery", "migrate", "reapStale", "pruneOutbox", "drain(", "housekeeping", "TARGET_KEY", "innerHTML"]) {
    assert.equal(block.includes(forbidden), false, `preview block must not contain ${forbidden}`);
  }
});

// ---------- one status function for counts, lists and "what to send next" ----------

const counts = (s) => [s.queued, s.sending, s.sent, s.needs_attention];
const legacyItem = (n, status, extra = {}) => ({
  key: `5:${n}`, issue: 5, commentId: n, author: "owner", createdAt: iso(n), body: `b${n}`, status,
  url: `https://github.com/${FULL}/issues/5#issuecomment-${n}`, ...extra,
});

test("a legacy sent item is counted as sent, not queued, before any outbox migration", () => {
  const legacy = [legacyItem(1, "sent", { sentAt: "2026-12-10T00:00:00.000Z" }), legacyItem(2, "queued")];
  const summary = core.summarize([], {}, legacy);                       // nothing migrated at all
  assert.deepEqual(counts(summary), [1, 0, 1, 0]);
  assert.equal(summary.lastSentAt, "2026-12-10T00:00:00.000Z");
  // monitor migrated the content, receiver has not migrated the status yet
  const inbox = legacy.map((l) => ({ key: l.key, issue: l.issue, commentId: l.commentId, createdAt: l.createdAt, author: "owner", body: l.body }));
  assert.deepEqual(counts(core.summarize(inbox, {}, legacy)), [1, 0, 1, 0]);
});

test("a legacy queued item is counted as queued", () => {
  assert.deepEqual(counts(core.summarize([], {}, [legacyItem(1, "queued")])), [1, 0, 0, 0]);
});

test("the outbox status wins over the legacy status", () => {
  const legacy = [legacyItem(1, "queued"), legacyItem(2, "sent", { sentAt: "2026-12-10T00:00:00.000Z" }), legacyItem(3, "sent", { sentAt: "2026-12-10T00:00:00.000Z" })];
  const inbox = legacy.map((l) => ({ key: l.key, issue: 5, commentId: l.commentId, createdAt: l.createdAt }));
  const outbox = {
    "5:1": { status: "sent", sentAt: "2026-12-11T00:00:00.000Z" },    // legacy said queued
    "5:2": { status: "needs_attention", note: "re-check" },           // legacy said sent
    "5:3": { status: "sending", owner: "r", attemptedAt: "2026-12-11T00:00:00Z" },
  };
  const byKey = Object.fromEntries(core.effectiveQueue(inbox, outbox, legacy).map((e) => [e.key, e.status]));
  assert.deepEqual(byKey, { "5:1": "sent", "5:2": "needs_attention", "5:3": "sending" });
  assert.deepEqual(counts(core.summarize(inbox, outbox, legacy)), [0, 1, 1, 1]);
});

test("every item is counted exactly once at every stage of the migration", async () => {
  const legacy = [
    legacyItem(1, "queued"), legacyItem(2, "sent", { sentAt: "2026-12-10T00:00:00.000Z" }),
    legacyItem(3, "sending", { attemptedAt: "2026-12-10T23:59:00.000Z" }), legacyItem(4, "needs_attention"),
    { key: "broken", status: "queued", body: "no ids" },
  ];
  const store = makeStore({ [core.keys.LEGACY_QUEUE_KEY]: legacy });
  const read = () => counts(core.summarize(inboxOf(store), outboxOf(store), store.get(core.keys.LEGACY_QUEUE_KEY, [])));
  const expected = [1, 1, 1, 2];
  assert.deepEqual(read(), expected);                                   // nothing migrated
  await monitorFor(makeGithub(), store).pollOnce();
  assert.deepEqual(read(), expected);                                   // monitor side migrated
  core.migrateOutbox(store);
  assert.deepEqual(read(), expected);                                   // both migrated
  assert.equal(core.effectiveQueue(inboxOf(store), outboxOf(store), legacy).length, 5);

  const other = makeStore({ [core.keys.LEGACY_QUEUE_KEY]: legacy });
  core.migrateOutbox(other);                                            // receiver side only
  assert.deepEqual(counts(core.summarize(inboxOf(other), outboxOf(other), legacy)), expected);
});

test("the counts do not depend on the selected conversation and nothing is written to compute them", () => {
  const legacy = [legacyItem(1, "sent", { sentAt: "2026-12-10T00:00:00.000Z" }), legacyItem(2, "queued")];
  const raw = { [core.keys.LEGACY_QUEUE_KEY]: legacy };
  const view = (target) => {
    const data = { ...raw, [TARGET_KEY]: target };
    const store = { get: (k, d) => (k in data ? structuredClone(data[k]) : d), set() { throw new Error("must not write"); } };
    return counts(core.summarize(store.get(core.keys.INBOX_KEY, []), store.get(core.keys.OUTBOX_KEY, {}), store.get(core.keys.LEGACY_QUEUE_KEY, [])));
  };
  assert.deepEqual(view(""), [1, 0, 1, 0]);                             // no receiving conversation
  assert.deepEqual(view("/c/selected"), [1, 0, 1, 0]);
});

test("the status function does not modify its inputs", () => {
  const legacy = deepFreeze([legacyItem(1, "sent"), legacyItem(2, "queued"), { key: "broken", status: "queued" }]);
  const inbox = deepFreeze([{ key: "5:2", issue: 5, commentId: 2, createdAt: iso(2) }]);
  const outbox = deepFreeze({ "5:9": { status: "sent", sentAt: "2026-12-10T00:00:00Z" } });
  assert.equal(core.effectiveQueue(inbox, outbox, legacy).length, 4);   // strict mode throws on any write
  core.summarize(inbox, outbox, legacy);
  core.nextQueued(inbox, outbox, legacy);
});

test("an item the old queue recorded as sent is never chosen to be sent again", () => {
  const legacy = [legacyItem(1, "sent", { sentAt: "2026-12-10T00:00:00.000Z" }), legacyItem(2, "queued")];
  const inbox = legacy.map((l) => ({ key: l.key, issue: 5, commentId: l.commentId, createdAt: l.createdAt, author: "owner", body: l.body }));
  assert.equal(core.nextQueued(inbox, {}, legacy).key, "5:2");           // no outbox record yet for 5:1
  assert.equal(core.nextQueued(inbox.slice(0, 1), {}, legacy), null);
});

test("the panel summary code reads storage only: no writes, migration or claim", () => {
  const source = fs.readFileSync(path.join(__dirname, "career_radar_bridge.user.js"), "utf8");
  const start = source.indexOf("    function render() {");
  const end = source.indexOf('    button(p, "현재 대화를');
  assert.ok(start > 0 && end > start);
  const block = source.slice(start, end).replace(/\/\/.*$/gm, "");
  assert.ok(block.includes("summarize("));
  for (const forbidden of ["GM_setValue", "store.set", ".set(", "migrate", "claim(", "reapStale", "housekeeping", "drain("]) {
    assert.equal(block.includes(forbidden), false, `render() must not contain ${forbidden}`);
  }
});

test("preview rows and the top numbers always agree, at every migration stage", () => {
  const legacy = [
    legacyItem(1, "queued"), legacyItem(2, "sent", { sentAt: "2026-12-10T00:00:00.000Z" }),
    legacyItem(3, "sending"), legacyItem(4, "needs_attention"), { key: "broken", status: "queued" },
  ];
  const inbox = legacy.slice(0, 3).map((l) => ({ key: l.key, issue: 5, commentId: l.commentId, createdAt: l.createdAt, author: "owner", body: l.body }));
  const outbox = { "5:1": { status: "sent", sentAt: "2026-12-11T00:00:00.000Z" }, "9:9": { status: "sent", sentAt: "2026-12-09T00:00:00.000Z" } };
  for (const [i, o, l] of [[[], {}, legacy], [inbox, {}, legacy], [inbox, outbox, legacy], [inbox, outbox, []]]) {
    const rows = core.buildPreview(i, o, l);
    const summary = core.summarize(i, o, l);
    const fromRows = (st) => rows.filter((r) => r.status === st).length;
    assert.deepEqual([fromRows("queued"), fromRows("sending"), fromRows("sent"), fromRows("needs_attention")], counts(summary));
    assert.equal(new Set(rows.map((r) => r.key)).size, rows.length);   // no double counting
  }
});

// ---------- manual skip / restore (explicit click only, outbox only) ----------

const NOW = "2026-12-11T01:00:00.000Z";
const snapshot = (store, k) => JSON.stringify(store.get(k, null));
const inboxEntry = (n) => ({ key: `5:${n}`, issue: 5, commentId: n, author: "owner", createdAt: iso(n), body: `b${n}`, url: `https://github.com/${FULL}/issues/5#issuecomment-${n}` });
const stateOf = (store) => Object.fromEntries(core.effectiveQueue(inboxOf(store), outboxOf(store), store.get(core.keys.LEGACY_QUEUE_KEY, [])).map((e) => [e.key, e.status]));

test("skip: queued -> skipped in the outbox only, with time and reason", () => {
  const store = makeStore({ [core.keys.INBOX_KEY]: [inboxEntry(1), inboxEntry(2)], [core.keys.LEGACY_QUEUE_KEY]: [legacyItem(1, "queued")] });
  const before = [snapshot(store, core.keys.INBOX_KEY), snapshot(store, core.keys.LEGACY_QUEUE_KEY)];
  assert.equal(core.skipItem(store, "5:1", NOW), true);
  const rec = outboxOf(store)["5:1"];
  assert.equal(rec.status, "skipped");
  assert.equal(rec.skippedAt, NOW);
  assert.ok(rec.note.includes("직접"));
  assert.deepEqual([snapshot(store, core.keys.INBOX_KEY), snapshot(store, core.keys.LEGACY_QUEUE_KEY)], before);
  assert.deepEqual(stateOf(store), { "5:1": "skipped", "5:2": "queued" });
  const s = core.summarize(inboxOf(store), outboxOf(store), store.get(core.keys.LEGACY_QUEUE_KEY, []));
  assert.deepEqual([s.queued, s.skipped], [1, 1]);
  assert.equal(core.buildPreview(inboxOf(store), outboxOf(store), []).find((r) => r.key === "5:1").status, "skipped");
});

test("restore: removes only the skipped record and the item is queued again", () => {
  const store = makeStore({ [core.keys.INBOX_KEY]: [inboxEntry(1), inboxEntry(2)] });
  core.skipItem(store, "5:1", NOW);
  core.finishDelivery(store, "5:2", "x", "sent");           // no record: must not change anything
  assert.equal(core.restoreItem(store, "5:2"), false);
  assert.equal(core.restoreItem(store, "5:1"), true);
  assert.deepEqual(outboxOf(store), {});
  assert.deepEqual(stateOf(store), { "5:1": "queued", "5:2": "queued" });
  assert.equal(core.restoreItem(store, "5:1"), false);       // nothing left to restore
});

test("a skipped item is never chosen for sending and cannot be claimed", () => {
  const store = makeStore({ [core.keys.INBOX_KEY]: [inboxEntry(1), inboxEntry(2)] });
  core.skipItem(store, "5:1", NOW);
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store), []).key, "5:2");
  assert.equal(core.claim(store, "5:1", "tab", NOW), false);
  assert.equal(outboxOf(store)["5:1"].status, "skipped");
  core.skipItem(store, "5:2", NOW);
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store), []), null);
});

test("an item that is already claimed is not skipped (no overwrite of a claim)", () => {
  const store = makeStore({ [core.keys.INBOX_KEY]: [inboxEntry(1)] });
  assert.equal(core.claim(store, "5:1", "tab", NOW), true);
  assert.equal(core.skipItem(store, "5:1", NOW), false);
  assert.equal(outboxOf(store)["5:1"].status, "sending");
});

test("skip is refused unless the effective status is queued", () => {
  const legacy = [legacyItem(1, "sent", { sentAt: NOW }), legacyItem(2, "needs_attention"), legacyItem(3, "sending"), { key: "broken", status: "queued" }];
  const store = makeStore({
    [core.keys.INBOX_KEY]: [inboxEntry(1), inboxEntry(4), inboxEntry(5), inboxEntry(6)],
    [core.keys.LEGACY_QUEUE_KEY]: legacy,
    [core.keys.OUTBOX_KEY]: { "5:4": { status: "sent", sentAt: NOW }, "5:5": { status: "needs_attention" }, "5:6": { status: "skipped", skippedAt: NOW } },
  });
  const before = snapshot(store, core.keys.OUTBOX_KEY);
  for (const key of ["5:1", "5:2", "5:3", "5:4", "5:5", "5:6", "legacy-unverified:3:broken", "broken", "9:9"]) {
    assert.equal(core.skipItem(store, key, NOW), false, key);
  }
  assert.equal(snapshot(store, core.keys.OUTBOX_KEY), before);
  for (const rec of [{ status: "sent" }, { status: "sending" }, { status: "needs_attention" }]) {
    const st = makeStore({ [core.keys.OUTBOX_KEY]: { "5:1": rec } });
    assert.equal(core.restoreItem(st, "5:1"), false);          // restore only undoes a skip
    assert.equal(outboxOf(st)["5:1"].status, rec.status);
  }
});

test("a legacy queued item can be skipped and stays skipped through migration and restore", async () => {
  const legacy = [legacyItem(1, "queued"), legacyItem(2, "queued")];
  const store = makeStore({ [core.keys.LEGACY_QUEUE_KEY]: legacy });         // nothing migrated yet
  assert.equal(core.skipItem(store, "5:1", NOW), true);
  assert.deepEqual(stateOf(store), { "5:1": "skipped", "5:2": "queued" });
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store), legacy), null); // not in the inbox yet
  await monitorFor(makeGithub(), store).pollOnce();                          // monitor copies content
  core.migrateOutbox(store);                                                 // receiver carries status
  assert.deepEqual(stateOf(store), { "5:1": "skipped", "5:2": "queued" });
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store), legacy).key, "5:2");
  assert.equal(core.restoreItem(store, "5:1"), true);
  assert.deepEqual(stateOf(store), { "5:1": "queued", "5:2": "queued" });
  assert.deepEqual(store.get(core.keys.LEGACY_QUEUE_KEY, []), legacy);        // old queue untouched
});

test("a skipped record survives housekeeping: it is not pruned and not reaped", () => {
  const old = "2026-01-01T00:00:00.000Z";
  const outbox = { "5:1": { status: "skipped", skippedAt: old } };
  assert.ok(core.pruneOutbox(outbox, [], Date.now())["5:1"]);
  assert.ok(core.pruneOutbox(outbox, [inboxEntry(1)], Date.now())["5:1"]);
  const store = makeStore({ [core.keys.OUTBOX_KEY]: outbox });
  assert.equal(core.reapStale(store, Date.now()), 0);
  assert.equal(outboxOf(store)["5:1"].status, "skipped");
});

test("rendering, preview and summary never skip or write anything", () => {
  const raw = { [core.keys.INBOX_KEY]: [inboxEntry(1)], [core.keys.LEGACY_QUEUE_KEY]: [legacyItem(2, "queued")] };
  const store = { get: (k, d) => (k in raw ? structuredClone(raw[k]) : d), set() { throw new Error("must not write"); } };
  core.previewFromStore(store);
  core.summarize(store.get(core.keys.INBOX_KEY, []), {}, store.get(core.keys.LEGACY_QUEUE_KEY, []));
  core.nextQueued(store.get(core.keys.INBOX_KEY, []), {}, store.get(core.keys.LEGACY_QUEUE_KEY, []));
  // the only callers of skipItem are the click handler: no timer, listener or housekeeping path
  const source = fs.readFileSync(path.join(__dirname, "career_radar_bridge.user.js"), "utf8");
  const calls = source.split("\n").map((l, i) => [i, l]).filter(([, l]) => /\bskipItem\(/.test(l) && !/function skipItem/.test(l));
  assert.equal(calls.length, 1);
  const at = calls[0][0];
  const context = source.split("\n").slice(Math.max(0, at - 6), at + 1).join("\n");
  assert.ok(context.includes('addEventListener("click"') && context.includes("window.confirm"));
  const start = source.indexOf("// ---- preview UI start");
  const end = source.indexOf("// ---- preview UI end ----");
  assert.ok(source.slice(start, end).includes("renderPreview(false)"));
  assert.equal(/setInterval\([^)]*skipItem|ValueChangeListener\([^)]*skipItem/.test(source), false);
});
