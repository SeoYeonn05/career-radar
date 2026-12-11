// Node tests for the Tampermonkey script core (no browser, no network, no real GitHub or ChatGPT).
// Run: node --test tools/tampermonkey/career_radar_bridge.test.js
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const core = require("./career_radar_bridge.user.js");

const GOLDEN = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "tests", "fixtures", "relay_golden.json"), "utf8"));
const FULL = "SeoYeonn05/career-radar";
const CLAUDE = "[CR-CLAUDE-REVIEW]";
const { INBOX_KEY, OUTBOX_KEY, TARGET_KEY, STATE_KEY } = core.keys;
const BASE = Date.parse("2026-12-11T00:00:00Z");
const INBOX_NUMBER = 13;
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
    now: () => BASE,
  };
  return store;
}

// Mirrors relay.py render_inbox_comment; the golden test proves both produce identical text.
async function renderRelay(source, { truncated = false } = {}) {
  const body = source.body;
  const meta = {
    author: source.author, association: source.association, body_sha256: await core.sha256Hex(body),
    comment_id: source.comment_id, created_at: source.created_at, issue: source.issue,
    repo: source.repo, truncated, url: source.url,
  };
  const json = JSON.stringify(Object.fromEntries(Object.keys(meta).sort().map((k) => [k, meta[k]])))
    .replace(/[<>&]|[^\x00-\x7f]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
  const longest = Math.max(0, ...(body.match(/`+/g) || []).map((m) => m.length));
  const fence = "`".repeat(Math.max(3, longest + 1));
  return [CLAUDE, `<!-- cr-relay:v1 ${json} -->`, "SUMMARY", "NOTICE", `${fence}text`, body, fence, "<!-- cr-relay:end -->"].join("\n");
}

const sourceOf = (n, over = {}) => {
  const base = { repo: FULL, issue: 5, comment_id: 1000 + n, author: "SeoYeonn05", association: "OWNER", created_at: iso(n), body: `${CLAUDE}\n\nbody ${n}` };
  const s = { ...base, ...over };
  const route = s.urlKind === "pull" ? "pull" : "issues";
  delete s.urlKind;
  s.url = `https://github.com/${s.repo}/${route}/${s.issue}#issuecomment-${s.comment_id}`;
  return s;
};

// A fake GitHub serving the Inbox comments endpoint (ascending by id, honouring page and since).
function makeGithub() {
  const gh = { inboxIssue: { number: INBOX_NUMBER, state: "open", body: "x\n<!-- cr-relay-inbox:v1 -->" }, comments: [], failPage: null, urls: [], headers: {}, status: null, nextId: 9000 };
  gh.addRaw = (over = {}) => {
    const id = over.id || ++gh.nextId;
    const item = {
      id, body: "", created_at: iso(id % 5000), updated_at: iso(id % 5000),
      user: { login: "github-actions[bot]", type: "Bot" },
      issue_url: `https://api.github.com/repos/${FULL}/issues/${INBOX_NUMBER}`,
      html_url: `https://github.com/${FULL}/issues/${INBOX_NUMBER}#issuecomment-${id}`,
      ...over,
    };
    gh.comments.push(item);
    return item;
  };
  gh.add = async (source, over = {}) => gh.addRaw({ body: await renderRelay(source), ...over });
  gh.request = async (url) => {
    gh.urls.push(url);
    const u = new URL(url);
    if (gh.status) return { status: gh.status, headers: gh.headers, body: "{}" };
    if (u.pathname === `/repos/${FULL}/issues/${INBOX_NUMBER}`) return { status: 200, headers: gh.headers, body: JSON.stringify(gh.inboxIssue) };
    assert.equal(u.pathname, `/repos/${FULL}/issues/${INBOX_NUMBER}/comments`, "only the Relay Inbox is ever read");
    const page = Number(u.searchParams.get("page"));
    if (gh.failPage === page) return { status: 500, headers: {}, body: "" };
    const since = u.searchParams.get("since");
    const sorted = gh.comments.filter((c) => c.updated_at >= since).sort((a, b) => a.id - b.id);
    return { status: 200, headers: gh.headers, body: JSON.stringify(sorted.slice((page - 1) * 100, page * 100)) };
  };
  return gh;
}

const monitorFor = (gh, store, inboxNumber = INBOX_NUMBER) =>
  core.createMonitor({ get: store.get, set: store.set, request: gh.request, now: store.now, inboxNumber: () => inboxNumber });

// ---------- cross-language format: Python golden files ----------

for (const c of GOLDEN) {
  test(`golden ${c.name}: JS renders and parses exactly what Python produced`, async () => {
    assert.equal(await renderRelay(c.source).then((t) => t.replace("SUMMARY\nNOTICE", c.comment.split("\n").slice(2, 4).join("\n"))), c.comment);
    const parsed = await core.parseRelayText(c.comment);
    assert.ok(parsed, "Python output must be accepted");
    assert.equal(parsed.body, c.source.body);
    assert.equal(parsed.meta.comment_id, c.source.comment_id);
    assert.equal(parsed.meta.issue, c.source.issue);
    assert.equal(parsed.meta.url, c.source.url);
  });
}

test("a body that looks like fences, markers and reply-to lines stays data", async () => {
  const hostile = GOLDEN.find((c) => c.name === "hostile");
  const parsed = await core.parseRelayText(hostile.comment);
  assert.equal(parsed.body, hostile.source.body);
  assert.ok(parsed.body.includes("<!-- cr-relay:end -->") && parsed.body.includes("[CR-CHATGPT-REVIEW]"));
});

// ---------- trust: who may put an item into the queue ----------

const botItem = async (n, over = {}) => ({
  id: 5000 + n, body: await renderRelay(sourceOf(n)), user: { login: "github-actions[bot]", type: "Bot" },
  issue_url: `https://api.github.com/repos/${FULL}/issues/${INBOX_NUMBER}`, html_url: `https://github.com/${FULL}/issues/${INBOX_NUMBER}#issuecomment-${5000 + n}`,
  ...over,
});

test("a valid bot-authored copy in the configured Inbox becomes a queue candidate keyed by the ORIGINAL comment", async () => {
  const c = await core.parseRelayComment(await botItem(1), INBOX_NUMBER);
  assert.equal(c.id, 1001);
  assert.equal(c.issue, 5);
  assert.equal(c.author, "SeoYeonn05");
  assert.equal(c.url, `https://github.com/${FULL}/issues/5#issuecomment-1001`);
  assert.equal(c.body, `${CLAUDE}\n\nbody 1`);
  assert.equal(c.relay.inboxCommentId, 5001);
});

test("PR comment URLs are accepted and retain the original PR link", async () => {
  const source = sourceOf(2, { urlKind: "pull" });
  const text = await renderRelay(source);
  const parsed = await core.parseRelayText(text);
  assert.ok(parsed);
  assert.equal(parsed.meta.url, `https://github.com/${FULL}/pull/5#issuecomment-1002`);
  const candidate = await core.parseRelayComment(await botItem(2, { body: text }), INBOX_NUMBER);
  assert.equal(candidate.url, source.url);
});

test("forged or misplaced copies are rejected", async () => {
  const good = await botItem(1);
  const rejects = [
    { ...good, user: { login: "SeoYeonn05", type: "User" } },                      // the owner pasting a fake copy
    { ...good, user: { login: "github-actions[bot]", type: "User" } },
    { ...good, user: { login: "github-actions", type: "Bot" } },
    { ...good, user: { login: "dependabot[bot]", type: "Bot" } },
    { ...good, user: null },
    { ...good, issue_url: `https://api.github.com/repos/${FULL}/issues/14` },        // another issue
    { ...good, issue_url: `https://api.github.com/repos/evil/repo/issues/${INBOX_NUMBER}` },
    { ...good, issue_url: undefined },
    { ...good, body: good.body.replace("body 1", "body 2") },                        // hash mismatch
    { ...good, body: good.body.replace("OWNER", "NONE") },
    { ...good, body: good.body.replace(FULL, "evil/repo").replace(new RegExp(FULL.replace("/", "\\/"), "g"), "evil/repo") },
    { ...good, body: good.body.replace("/issues/5#", "/issues/6#") },
    { ...good, body: good.body.replace(CLAUDE, "[CR-CHATGPT-REVIEW]") },
    { ...good, body: good.body.replace("cr-relay:v1", "cr-relay:v9") },
    { ...good, body: "" }, { ...good, body: null }, { ...good, id: "x" }, null, "str",
  ];
  for (const [i, item] of rejects.entries()) assert.equal(await core.parseRelayComment(item, INBOX_NUMBER), null, `reject case ${i}`);
  assert.equal(await core.parseRelayComment(good, 14), null, "the configured Inbox number must match the comment's issue");
  assert.equal(await core.parseRelayComment(good, 0), null);
  const selfRelay = await botItem(2, { body: await renderRelay(sourceOf(2, { issue: INBOX_NUMBER })) });
  assert.equal(await core.parseRelayComment(selfRelay, INBOX_NUMBER), null, "an Inbox copy of an Inbox comment is never queued");
});

test("metadata with extra, missing or wrong-typed fields is rejected", async () => {
  const text = await renderRelay(sourceOf(1));
  for (const swap of [['"truncated":false', '"truncated":0'], ['"comment_id":1001', '"comment_id":"1001"'], ['"issue":5', '"issue":5.5'],
    ['"author":"SeoYeonn05"', '"author":"x y"'], ['"truncated":false,', '"truncated":false,"extra":1,'], ['"created_at":"', '"created_at":"x']]) {
    assert.equal(await core.parseRelayText(text.replace(swap[0], swap[1])), null, swap.join(" -> "));
  }
});

// ---------- monitor against the fake Inbox ----------

const inboxOf = (store) => store.get(INBOX_KEY, []);
const outboxOf = (store) => store.get(OUTBOX_KEY, {});
const statusMap = (store) => Object.fromEntries(core.effectiveQueue(inboxOf(store), outboxOf(store), store.get(core.keys.LEGACY_QUEUE_KEY, [])).map((e) => [e.key, e.status]));

test("the monitor reads only the Inbox issue, never other issues, PRs or the repository feed", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  await monitorFor(gh, makeStore()).pollOnce();
  assert.ok(gh.urls.length >= 1 && gh.urls.every((u) => u === `https://api.github.com/repos/${FULL}/issues/${INBOX_NUMBER}` || u.startsWith(`https://api.github.com/repos/${FULL}/issues/${INBOX_NUMBER}/comments?`)));
});

test("without an Inbox number the monitor is idle and makes no request and no write", async () => {
  const gh = makeGithub();
  const store = makeStore();
  const result = await monitorFor(gh, store, null).pollOnce();
  assert.equal(result.idle, true);
  assert.equal(gh.urls.length, 0);
  assert.equal(store.data.size, 0);
});

test("copies are queued with the original URL, author, time, issue and comment id", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  await gh.add(sourceOf(2, { issue: 7 }));
  const store = makeStore();
  const result = await monitorFor(gh, store).pollOnce();
  assert.deepEqual([result.added, result.rejected], [2, 0]);
  const items = Object.fromEntries(inboxOf(store).map((i) => [i.key, i]));
  assert.deepEqual(Object.keys(items).sort(), ["5:1001", "7:1002"]);
  assert.deepEqual(
    [items["5:1001"].issue, items["5:1001"].commentId, items["5:1001"].author, items["5:1001"].createdAt, items["5:1001"].url, items["5:1001"].body],
    [5, 1001, "SeoYeonn05", iso(1), `https://github.com/${FULL}/issues/5#issuecomment-1001`, `${CLAUDE}\n\nbody 1`],
  );
  assert.equal(statusMap(store)["5:1001"], "queued");
});

test("a second poll adds nothing; a duplicate copy of the same source comment is queued once", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  await gh.add(sourceOf(1));                        // the relay ran twice for the same event
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  assert.equal((await monitor.pollOnce()).added, 1);
  assert.equal((await monitor.pollOnce()).added, 0);
  assert.equal(inboxOf(store).length, 1);
  store.data.delete(STATE_KEY);                     // even a lost cursor cannot duplicate the queue item
  assert.equal((await monitor.pollOnce()).added, 0);
  assert.equal(inboxOf(store).length, 1);
});

test("rejected copies are counted, never queued, and the cursor still moves past them", async () => {
  const gh = makeGithub();
  gh.addRaw({ body: await renderRelay(sourceOf(1)), user: { login: "SeoYeonn05", type: "User" } });
  gh.addRaw({ body: "[CR-CLAUDE-REVIEW]\nnot a relay" });
  await gh.add(sourceOf(2));
  const store = makeStore();
  const result = await monitorFor(gh, store).pollOnce();
  assert.deepEqual([result.added, result.rejected], [1, 2]);
  assert.deepEqual(inboxOf(store).map((i) => i.key), ["5:1002"]);
  assert.equal((await monitorFor(gh, store).pollOnce()).added, 0, "overlap re-reads are harmless");
  assert.equal(inboxOf(store).length, 1);
});

test("comments created later are picked up incrementally, oldest first", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  await gh.add(sourceOf(3));
  await gh.add(sourceOf(2));
  assert.equal((await monitor.pollOnce()).added, 2);
  assert.deepEqual(inboxOf(store).map((i) => i.key).sort(), ["5:1001", "5:1002", "5:1003"]);
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store)).key, "5:1001");
});

test("first run queues only copies from the last 7 days", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1), { updated_at: "2026-11-01T00:00:00Z", created_at: "2026-11-01T00:00:00Z" });
  await gh.add(sourceOf(2));
  const store = makeStore();
  const result = await monitorFor(gh, store).pollOnce();
  assert.equal(result.initialized, true);
  assert.deepEqual(inboxOf(store).map((i) => i.key), ["5:1002"]);
});

test("changing the Inbox number restarts the cursor", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  const store = makeStore();
  await monitorFor(gh, store).pollOnce();
  assert.equal(store.get(STATE_KEY).inbox, INBOX_NUMBER);
  const gh14 = makeGithub();
  gh14.request = async (url) => {
    if (url.endsWith("/issues/14")) return { status: 200, headers: {}, body: JSON.stringify({ number: 14, state: "open", body: "<!-- cr-relay-inbox:v1 -->" }) };
    assert.ok(url.includes("/issues/14/comments"));
    return { status: 200, headers: {}, body: "[]" };
  };
  const result = await monitorFor(gh14, store, 14).pollOnce();
  assert.equal(result.initialized, true);
  assert.equal(store.get(STATE_KEY).inbox, 14);
});

test("a failing page changes neither the queue nor the cursor", async () => {
  const gh = makeGithub();
  for (let i = 1; i <= 120; i++) await gh.add(sourceOf(i, { comment_id: 2000 + i }), { id: 6000 + i });
  gh.failPage = 2;
  const store = makeStore();
  await assert.rejects(monitorFor(gh, store).pollOnce(), (e) => e.status === 500);
  assert.equal(store.data.has(INBOX_KEY) && inboxOf(store).length, false);
  assert.equal(store.data.has(STATE_KEY), false);
  gh.failPage = null;
  assert.equal((await monitorFor(gh, store).pollOnce()).added, 120);
});

test("more than one page is read in order without gaps", async () => {
  const gh = makeGithub();
  for (let i = 1; i <= 230; i++) await gh.add(sourceOf(i % 4000, { comment_id: 3000 + i }), { id: 7000 + i });
  const store = makeStore();
  assert.equal((await monitorFor(gh, store).pollOnce()).added, 230);
  assert.equal(new Set(inboxOf(store).map((i) => i.key)).size, 230);
});

test("a crash between the inbox write and the state write does not duplicate the item", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  const store = makeStore();
  store.failSetFor = STATE_KEY;
  await assert.rejects(monitorFor(gh, store).pollOnce(), /storage write failed/);
  assert.equal(inboxOf(store).length, 1);
  store.failSetFor = null;
  assert.equal((await monitorFor(gh, store).pollOnce()).added, 0);
  assert.equal(inboxOf(store).length, 1);
});

test("a copy found while the receiver is delivering another is not lost", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  assert.ok(core.claim(store, "5:1001", "tab-r", "2026-12-11T00:00:00Z"));
  await gh.add(sourceOf(2));
  await monitor.pollOnce();
  core.finishDelivery(store, "5:1001", "tab-r", "sent", { sentAt: "2026-12-11T00:00:05Z" });
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store)).key, "5:1002");
});

test("the monitor never writes the outbox and the receiver never writes the inbox", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  const store = makeStore({ [OUTBOX_KEY]: { "5:900": { status: "sent", sentAt: "2026-12-10T00:00:00.000Z" } } });
  const writes = [];
  const realSet = store.set;
  store.set = (k, v) => { writes.push(k); realSet(k, v); };
  await monitorFor(gh, store).pollOnce();
  assert.ok(!writes.includes(OUTBOX_KEY));
  writes.length = 0;
  const inboxBefore = JSON.stringify(store.data.get(INBOX_KEY));
  core.claim(store, "5:1001", "t", "2026-12-11T00:00:00Z");
  core.finishDelivery(store, "5:1001", "t", "sent", {});
  core.reapStale(store, BASE);
  store.set(OUTBOX_KEY, core.pruneOutbox(outboxOf(store), inboxOf(store), BASE));
  assert.ok(!writes.includes(INBOX_KEY) && JSON.stringify(store.data.get(INBOX_KEY)) === inboxBefore);
});

test("a number that is not the dedicated Relay Inbox is refused before anything is read or written", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  for (const bad of [{ body: "ordinary issue" }, { body: null }, { body: "x <!-- cr-relay-inbox:v1 -->" }, { state: "closed" }, { pull_request: {} }, { number: 99 }]) {
    gh.inboxIssue = { number: INBOX_NUMBER, state: "open", body: "<!-- cr-relay-inbox:v1 -->", ...bad };
    const store = makeStore();
    await assert.rejects(monitorFor(gh, store).pollOnce(), /Relay Inbox 설정 오류/);
    assert.equal(store.data.size, 0, JSON.stringify(bad));
    assert.ok(gh.urls.every((u) => !u.includes("/comments")), "comments are never read");
  }
});

test("inboxIssueProblem accepts only the open issue carrying the identifier line", () => {
  const ok = { number: 13, state: "open", body: "a\r\n<!-- cr-relay-inbox:v1 -->\r\n" };
  assert.equal(core.inboxIssueProblem(ok, 13), null);
  for (const bad of [null, {}, { ...ok, number: 14 }, { ...ok, state: "closed" }, { ...ok, pull_request: {} }, { ...ok, body: "" }]) assert.notEqual(core.inboxIssueProblem(bad, 13), null);
});

// A restart: STATE_KEY already holds Inbox #13 and a cursor, but the new script instance has verified nothing.
const storedState = () => ({ schema: 3, inbox: INBOX_NUMBER, cursor: iso(2), seen: {} });
const commentsCalls = (gh) => gh.urls.filter((u) => u.includes("/comments"));
const issueCalls = (gh) => gh.urls.filter((u) => u.endsWith(`/issues/${INBOX_NUMBER}`));

test("restart with a stored cursor: the identifier is checked first, then comments are read", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(3));
  const store = makeStore({ [STATE_KEY]: storedState() });
  const result = await monitorFor(gh, store).pollOnce();
  assert.equal(result.initialized, false);
  assert.equal(result.added, 1);
  assert.equal(gh.urls.indexOf(issueCalls(gh)[0]), 0, "the issue body is requested before anything else");
  assert.ok(commentsCalls(gh).length >= 1);
});

test("restart with a stored cursor and no identifier: error, 0 comments calls, 0 storage writes", async () => {
  for (const body of ["ordinary issue", null, "x <!-- cr-relay-inbox:v1 -->"]) {
    const gh = makeGithub();
    await gh.add(sourceOf(3));
    gh.inboxIssue = { number: INBOX_NUMBER, state: "open", body };
    const store = makeStore({ [STATE_KEY]: storedState() });
    let writes = 0;
    const realSet = store.set;
    store.set = (k, v) => { writes++; realSet(k, v); };
    await assert.rejects(monitorFor(gh, store).pollOnce(), /Relay Inbox 설정 오류/);
    assert.equal(commentsCalls(gh).length, 0);
    assert.equal(writes, 0);
    assert.deepEqual(store.get(STATE_KEY), storedState());
    assert.equal(store.data.has(INBOX_KEY), false);
  }
});

test("a verified Inbox number is not re-verified by the same instance, but a new instance or a new number is", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  const store = makeStore();
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  await monitor.pollOnce();
  await monitor.pollOnce();
  assert.equal(issueCalls(gh).length, 1);
  await monitorFor(gh, store).pollOnce();                      // "page reload"
  assert.equal(issueCalls(gh).length, 2);
  // changed number: the setting is read on every poll
  let number = INBOX_NUMBER;
  const seen = [];
  const switching = core.createMonitor({
    get: store.get, set: store.set, now: store.now, inboxNumber: () => number,
    request: async (url) => {
      seen.push(url);
      if (url.endsWith("/issues/14")) return { status: 200, headers: {}, body: JSON.stringify({ number: 14, state: "open", body: "<!-- cr-relay-inbox:v1 -->" }) };
      if (url.includes("/comments")) return { status: 200, headers: {}, body: "[]" };
      return gh.request(url);
    },
  });
  await switching.pollOnce();
  number = 14;
  await switching.pollOnce();
  number = 14;
  await switching.pollOnce();
  assert.equal(seen.filter((u) => u.endsWith("/issues/14")).length, 1);
  assert.equal(seen.filter((u) => u.endsWith("/issues/13")).length, 1);
  number = INBOX_NUMBER;
  await switching.pollOnce();
  assert.equal(seen.filter((u) => u.endsWith("/issues/13")).length, 2, "switching back is verified again");
});

test("a failed verification is retried on the next poll, not remembered as verified", async () => {
  const gh = makeGithub();
  gh.inboxIssue = { number: INBOX_NUMBER, state: "open", body: "nope" };
  const monitor = monitorFor(gh, makeStore());
  await assert.rejects(monitor.pollOnce(), /설정 오류/);
  gh.inboxIssue = { number: INBOX_NUMBER, state: "open", body: "<!-- cr-relay-inbox:v1 -->" };
  await monitor.pollOnce();
  assert.ok(commentsCalls(gh).length >= 1);
});

test("manual and timed polls both obey the monitor lease", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(1));
  const store = makeStore();
  const a = monitorFor(gh, store);
  const b = monitorFor(gh, store);
  assert.equal((await a.pollIfLeader("tab-a", 1000)).added, 1);
  const before = gh.urls.length;
  assert.deepEqual(await b.pollIfLeader("tab-b", 1000), { skipped: true });
  assert.equal(gh.urls.length, before, "a tab without the lease makes no request");
  assert.equal(inboxOf(store).length, 1);
  assert.equal((await a.pollIfLeader("tab-a", 1000)).skipped, undefined, "the holder may poll again");
  const src = fs.readFileSync(path.join(__dirname, "career_radar_bridge.user.js"), "utf8");
  assert.ok(!/run\(manual\)[\s\S]{0,400}!manual &&/.test(src) && src.includes("monitor.pollIfLeader(tabId"), "the manual path is not exempt");
});

// ---------- kill switch support, conversation targets, delivery confirmation ----------

test("releaseClaim returns only the owner's still-sending claim to the queue", () => {
  const store = makeStore({ [INBOX_KEY]: [{ key: "5:1", issue: 5, commentId: 1, createdAt: iso(1) }] });
  assert.ok(core.claim(store, "5:1", "tab-a", "2026-12-11T00:00:00Z"));
  assert.equal(core.releaseClaim(store, "5:1", "tab-b"), false);
  assert.equal(statusMap(store)["5:1"], "sending");
  assert.equal(core.releaseClaim(store, "5:1", "tab-a"), true);
  assert.equal(statusMap(store)["5:1"], "queued");
  core.claim(store, "5:1", "tab-a", "2026-12-11T00:00:00Z");
  core.finishDelivery(store, "5:1", "tab-a", "sent", {});
  assert.equal(core.releaseClaim(store, "5:1", "tab-a"), false, "a finished delivery is never taken back");
});

test("only a concrete conversation path is a valid target", () => {
  for (const ok of ["/c/abc-123", "/c/0123abcd-ef01-2345-6789-abcdefabcdef", "/g/g-abc/c/abc-123", "/c/abc/"]) assert.equal(core.isConversationPath(ok), true, ok);
  for (const bad of ["/", "", "/c/", "/c", "/c/abc/def", "/share/abc", "/g/g-abc", "/c/abc?x=1", "/c/a b", null, undefined, 5]) assert.equal(core.isConversationPath(bad), false, String(bad));
});

test("the Inbox setting accepts only a plain positive integer", () => {
  assert.equal(core.parseInboxSetting("13"), 13);
  assert.equal(core.parseInboxSetting(" 13 "), 13);
  for (const bad of ["", "0", "-1", "1.5", "13a", "abc", "1e3", "9999999999", null, undefined]) assert.equal(core.parseInboxSetting(bad), null, String(bad));
});

const instant = async () => {};

function fakeSendButton({ visible = true, disabled = false, ariaDisabled = null, inPanel = false, form = null } = {}) {
  return {
    disabled,
    getClientRects: () => (visible ? [{}] : []),
    getAttribute: (name) => (name === "aria-disabled" ? ariaDisabled : null),
    closest: (selector) => {
      if (selector === "#cr-bridge-chatgpt-panel") return inPanel ? {} : null;
      if (selector === "form") return form;
      return null;
    },
  };
}

function fakeQueryNode(parent, matches = {}) {
  return {
    parentElement: parent,
    querySelectorAll: (selector) => matches[selector] || [],
  };
}

test("send button lookup searches the composer's form, including submit fallback", () => {
  const form = fakeQueryNode(null);
  const send = fakeSendButton({ form });
  form.querySelectorAll = (selector) => selector === 'button[type="submit"]' ? [send] : [];
  const composer = { parentElement: form, closest: (selector) => (selector === "form" ? form : null) };
  assert.equal(core.findSendButton(composer, { body: form }), send);
});

test("send button lookup walks beyond eight ancestors when no form is present", () => {
  const send = fakeSendButton();
  const selector = 'button[aria-label*="Send"]';
  const body = fakeQueryNode(null, { [selector]: [send] });
  let node = body;
  for (let i = 0; i < 12; i++) node = fakeQueryNode(node);
  const composer = { parentElement: node, closest: () => null };
  assert.equal(core.findSendButton(composer, { body }), send);
});

test("send button lookup ignores hidden and bridge-panel buttons, then finds a visible control", () => {
  const selector = 'button[data-testid="send-button"]';
  const form = fakeQueryNode(null, { [selector]: [] });
  const hidden = fakeSendButton({ visible: false, form });
  const panel = fakeSendButton({ inPanel: true, form });
  const actual = fakeSendButton({ form });
  form.querySelectorAll = (name) => (name === selector ? [hidden, panel, actual] : []);
  const composer = { parentElement: form, closest: (name) => (name === "form" ? form : null) };
  assert.equal(core.findSendButton(composer, { body: form }), actual);
});

test("send button lookup preserves a disabled result only when no enabled control exists", () => {
  const selector = 'button[data-testid="send-button"]';
  const disabled = fakeSendButton({ ariaDisabled: "true" });
  const form = fakeQueryNode(null, { [selector]: [disabled] });
  disabled.closest = (name) => (name === "form" ? form : null);
  const composer = { parentElement: form, closest: (name) => (name === "form" ? form : null) };
  assert.equal(core.findSendButton(composer, { body: form }), disabled);
});



test("delivery is confirmed only when the composer is empty AND the token is on the page", async () => {
  let ticks = 0;
  const read = { composer: () => (ticks++ < 2 ? "typed text" : ""), page: () => (ticks > 3 ? "... CRB-token ..." : "other") };
  assert.deepEqual(await core.confirmDelivery(read, "CRB-token", { sleep: instant, timeoutMs: 10000, intervalMs: 1000 }), { sent: true, composerCleared: true });
});

test("an empty composer without the token is unconfirmed (never sent)", async () => {
  const out = await core.confirmDelivery({ composer: () => "", page: () => "nothing" }, "CRB-x", { sleep: instant, timeoutMs: 3000 });
  assert.deepEqual(out, { sent: false, composerCleared: true });
});

test("a composer that never empties is unconfirmed even if the token is visible", async () => {
  const out = await core.confirmDelivery({ composer: () => "still here CRB-x", page: () => "CRB-x" }, "CRB-x", { sleep: instant, timeoutMs: 3000 });
  assert.deepEqual(out, { sent: false, composerCleared: false });
});

test("a needs-attention delivery can be marked sent only by explicit resolution", () => {
  const store = makeStore({
    [core.keys.INBOX_KEY]: [inboxEntry(1)],
    [core.keys.OUTBOX_KEY]: { "5:1": { status: "needs_attention", note: "ambiguous" } },
  });
  assert.equal(core.markNeedsAttentionSent(store, "5:1", NOW), true);
  assert.equal(outboxOf(store)["5:1"].status, "sent");
  assert.equal(outboxOf(store)["5:1"].sentAt, NOW);
  assert.ok(outboxOf(store)["5:1"].note.includes("직접 확인"));
  assert.equal(core.markNeedsAttentionSent(store, "5:1", NOW), false);
});

test("a needs-attention delivery can be requeued only after an explicit resolution", () => {
  const store = makeStore({
    [core.keys.INBOX_KEY]: [inboxEntry(1)],
    [core.keys.OUTBOX_KEY]: { "5:1": { status: "needs_attention", note: "ambiguous" } },
  });
  assert.equal(core.retryNeedsAttention(store, "5:1"), true);
  assert.equal(outboxOf(store)["5:1"], undefined);
  assert.equal(stateOf(store)["5:1"], "queued");
  assert.equal(core.retryNeedsAttention(store, "5:1"), false);
});

test("needs-attention resolution cannot overwrite sent, skipped or sending states", () => {
  for (const status of ["sent", "skipped", "sending", "queued"]) {
    const store = makeStore({ [core.keys.OUTBOX_KEY]: { "5:1": { status } } });
    assert.equal(core.markNeedsAttentionSent(store, "5:1", NOW), false, status);
    assert.equal(core.retryNeedsAttention(store, "5:1"), false, status);
    assert.equal(outboxOf(store)["5:1"].status, status);
  }
});

test("the auto-send switch defaults to OFF and the receiver is gated on it", () => {
  const src = fs.readFileSync(path.join(__dirname, "career_radar_bridge.user.js"), "utf8");
  assert.match(src, /GM_getValue\(AUTO_SEND_KEY, false\) === true/);
  assert.match(src, /if \(!autoSendOn\(\)\) return;\s*\/\/ kill switch/);
  assert.match(src, /if \(!autoSendOn\(\) \|\| !selected\(\)\) \{\s*clearComposer\(el\);\s*releaseClaim/);
  assert.equal(core.keys.AUTO_SEND_KEY, "cr_bridge_auto_send_v1");
});

test("the script no longer watches github.com or repository-wide feeds", () => {
  const src = fs.readFileSync(path.join(__dirname, "career_radar_bridge.user.js"), "utf8");
  assert.deepEqual([...src.matchAll(/^\/\/ @match\s+(\S+)/gm)].map((m) => m[1]), ["https://chatgpt.com/*"]);
  assert.deepEqual([...src.matchAll(/^\/\/ @connect\s+(\S+)/gm)].map((m) => m[1]), ["api.github.com"]);
  assert.ok(!/issues\/comments\?/.test(src) && !/startGithubMonitor|scanRepo|parseRepoComments/.test(src));
  assert.ok(!/\bGM_listValues\b/.test(src));
});

test("the prompt keeps relay metadata, source facts and the comment body apart", () => {
  const src = fs.readFileSync(path.join(__dirname, "career_radar_bridge.user.js"), "utf8");
  for (const needle of ["relay: {", "source: {", "source_comment_body: item.body", "delivery_token: "]) assert.ok(src.includes(needle), needle);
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
    if (i % 3 === 1) outbox[key] = { status: "sending", owner: "x", attemptedAt: "2026-12-10T23:59:00.000Z" };
    if (i % 3 === 2) outbox[key] = { status: "needs_attention", note: "check" };
  }
  inbox.push({ key: "9:1", issue: 9, commentId: 1, createdAt: iso(1) }, { key: "9:2", issue: 9, commentId: 2, createdAt: iso(2) });
  outbox["9:1"] = { status: "sent", sentAt: "2026-10-01T00:00:00.000Z" };    // old: may age out
  outbox["9:2"] = { status: "sent", sentAt: "2026-12-10T00:00:00.000Z" };    // recent: kept
  const store = makeStore({ [INBOX_KEY]: inbox, [OUTBOX_KEY]: outbox });
  const monitor = monitorFor(gh, store);
  await monitor.pollOnce();
  await gh.add(sourceOf(20));
  await monitor.pollOnce();
  const keys = inboxOf(store).map((i) => i.key);
  assert.equal(keys.filter((k) => k.startsWith("9:1") && k !== "9:1").length, 150);
  assert.ok(keys.includes("9:2") && !keys.includes("9:1") && keys.includes("5:1020"));
  const pruned = core.pruneOutbox(outbox, inbox, BASE);
  assert.ok(pruned["9:1"], "old sent record is kept while the inbox still has the item");
  assert.equal(core.pruneOutbox(outbox, inbox.filter((i) => i.key !== "9:1"), BASE)["9:1"], undefined);
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store)).key, "9:1000");   // oldest undelivered goes first
  assert.equal(statusMap(store)["5:1020"], "queued");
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

const legacyStore = () => makeStore({ [TARGET_KEY]: "/c/abc-123", [core.keys.LEGACY_QUEUE_KEY]: LEGACY_QUEUE });
const LEGACY_KEYS = [core.keys.LEGACY_QUEUE_KEY, TARGET_KEY];

function migrateBothSides(store, receiverFirst) {
  if (receiverFirst) core.migrateOutbox(store);
  core.migrateInbox(store);
  core.migrateOutbox(store);
}

for (const receiverFirst of [false, true]) {
  test(`v0.1.x queue migrates without loss (${receiverFirst ? "receiver" : "monitor"} first)`, () => {
    const store = legacyStore();
    const before = JSON.stringify(LEGACY_KEYS.map((k) => store.get(k)));
    migrateBothSides(store, receiverFirst);
    assert.equal(JSON.stringify(LEGACY_KEYS.map((k) => store.get(k))), before);   // old queue and target untouched
    const inbox = Object.fromEntries(inboxOf(store).map((i) => [i.key, i]));
    assert.deepEqual(Object.keys(inbox).sort(), ["5:100", "5:101", "5:104", "5:105"]);
    assert.deepEqual(statusMap(store)["5:101"], "queued");
    assert.equal(statusMap(store)["5:100"], "sent");
    assert.equal(statusMap(store)["5:104"], "sending");
    assert.equal(statusMap(store)["5:105"], "needs_attention");
    const unverified = Object.entries(outboxOf(store)).filter(([k]) => k.startsWith("legacy-unverified:"));
    assert.equal(unverified.length, 2);
    assert.ok(unverified.every(([, r]) => r.status === "needs_attention" && r.legacyItem));
    assert.deepEqual([core.nextQueued(inboxOf(store), outboxOf(store)).key], ["5:101"]);
  });
}

test("migration is idempotent", () => {
  const store = legacyStore();
  migrateBothSides(store, false);
  const afterFirst = JSON.stringify([...store.data]);
  migrateBothSides(store, false);
  migrateBothSides(store, true);
  assert.equal(JSON.stringify([...store.data]), afterFirst);
});

test("an item the old queue already sent is never delivered again when the Inbox relays it", async () => {
  const gh = makeGithub();
  await gh.add(sourceOf(100, { comment_id: 100, issue: 5 }));           // same key 5:100 as the legacy sent item
  const store = legacyStore();
  await monitorFor(gh, store).pollOnce();
  assert.equal(inboxOf(store).filter((i) => i.key === "5:100").length, 1);
  assert.equal(statusMap(store)["5:100"], "sent");
  assert.notEqual(core.nextQueued(inboxOf(store), outboxOf(store), store.get(core.keys.LEGACY_QUEUE_KEY, []))?.key, "5:100");
});

test("a 150-item v0.1.x queue loses nothing in migration", () => {
  const legacy = Array.from({ length: 150 }, (_, i) => ({
    key: `7:${500 + i}`, issue: 7, commentId: 500 + i, createdAt: iso(i), status: ["queued", "needs_attention", "sending"][i % 3],
    attemptedAt: "2026-12-10T23:59:00.000Z",
  }));
  const store = makeStore({ [core.keys.LEGACY_QUEUE_KEY]: legacy });
  migrateBothSides(store, false);
  assert.equal(inboxOf(store).length, 150);
  const summary = core.summarize(inboxOf(store), outboxOf(store));
  assert.deepEqual([summary.queued, summary.sending, summary.needs_attention], [50, 50, 50]);
});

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
  const monitor = core.createMonitor({ get: store.get, set: store.set, inboxNumber: () => INBOX_NUMBER, request: async () => ({}), now: () => now });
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
  const end = source.indexOf('    var autoButton');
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

test("a needs_attention inbox item can be skipped without sending and restored to the queue", () => {
  const store = makeStore({
    [core.keys.INBOX_KEY]: [inboxEntry(1), inboxEntry(2)],
    [core.keys.OUTBOX_KEY]: { "5:1": { status: "needs_attention", owner: "tab", attemptedAt: NOW, note: "ambiguous" } },
  });
  const beforeInbox = snapshot(store, core.keys.INBOX_KEY);
  assert.equal(core.skipItem(store, "5:1", NOW), true);
  assert.equal(outboxOf(store)["5:1"].status, "skipped");
  assert.equal(outboxOf(store)["5:1"].owner, "tab");
  assert.deepEqual(stateOf(store), { "5:1": "skipped", "5:2": "queued" });
  assert.equal(core.nextQueued(inboxOf(store), outboxOf(store), []).key, "5:2");
  assert.equal(snapshot(store, core.keys.INBOX_KEY), beforeInbox);
  assert.equal(core.restoreItem(store, "5:1"), true);
  assert.deepEqual(stateOf(store), { "5:1": "queued", "5:2": "queued" });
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

test("skip rejects sent, sending, skipped and legacy attention items, but permits inbox needs_attention", () => {
  const legacy = [legacyItem(1, "sent", { sentAt: NOW }), legacyItem(2, "needs_attention"), legacyItem(3, "sending"), { key: "broken", status: "queued" }];
  const store = makeStore({
    [core.keys.INBOX_KEY]: [inboxEntry(1), inboxEntry(4), inboxEntry(5), inboxEntry(6)],
    [core.keys.LEGACY_QUEUE_KEY]: legacy,
    [core.keys.OUTBOX_KEY]: { "5:4": { status: "sent", sentAt: NOW }, "5:5": { status: "needs_attention", owner: "tab", attemptedAt: NOW }, "5:6": { status: "skipped", skippedAt: NOW } },
  });
  for (const key of ["5:1", "5:2", "5:3", "5:4", "5:6", "legacy-unverified:3:broken", "broken", "9:9"]) {
    const before = snapshot(store, core.keys.OUTBOX_KEY);
    assert.equal(core.skipItem(store, key, NOW), false, key);
    assert.equal(snapshot(store, core.keys.OUTBOX_KEY), before);
  }
  assert.equal(core.skipItem(store, "5:5", NOW), true);
  assert.equal(outboxOf(store)["5:5"].status, "skipped");
  assert.equal(outboxOf(store)["5:5"].owner, "tab");               // retain delivery diagnostics
  assert.equal(outboxOf(store)["5:5"].skippedAt, NOW);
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
