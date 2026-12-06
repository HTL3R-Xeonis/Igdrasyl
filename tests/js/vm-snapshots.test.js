"use strict";

// The pure part of vm-snapshots.js (between its "pure functions begin/end" markers): ages, facts, the revert/delete questions,
// the form body, the job text and the polling. The part after the markers touches the DOM and is not run here.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function pureSource() {
  const text = fs.readFileSync("app/static/vm-snapshots.js", "utf8");
  const start = text.indexOf("// [pure functions begin]");
  const end = text.indexOf("// [pure functions end]");
  assert.ok(start >= 0 && end > start, "the pure-functions markers are missing");
  return text.slice(start, end);
}

function coreSource() {
  const text = fs.readFileSync("app/static/core.js", "utf8");
  const start = text.indexOf("async function responseReason(");
  assert.ok(start >= 0);
  return text.slice(start, text.indexOf("\n}\n", start) + 3);
}

function load(fetchImpl = async () => { throw new Error("no request expected"); }) {
  const sandbox = {
    fetch: fetchImpl,
    setTimeout: (fn) => { fn(); return 0; }, // no real waiting between polls
    Promise, Error, Math, String, Number, isFinite, Array, JSON,
  };
  vm.runInNewContext(
    `${coreSource()}\n${pureSource()}\nthis.api = { vmSnapshotAgeText, vmSnapshotDescendants, vmSnapshotFacts, vmSnapshotRevertMessage, ` +
      "vmSnapshotDeleteQuestion, vmSnapshotCreateBody, vmSnapshotJobText, vmSnapshotResultLines, waitForVmSnapshotJob };",
    sandbox,
  );
  // what the sandbox builds has the sandbox's own Array/Object: hand out plain copies so deepEqual compares like with like
  const plain = (value) => (value && typeof value === "object" && typeof value.then !== "function" ? JSON.parse(JSON.stringify(value)) : value);
  return Object.fromEntries(Object.entries(sandbox.api).map(([name, fn]) => [name, (...args) => plain(fn(...args))]));
}

const json = (status, body) => ({ ok: status < 400, status, json: async () => body });

const ROWS = [
  { id: "1", name: "base", parent_id: null, depth: 0, current: false, has_memory: false, quiesced: false, age_days: 9.2, expires_at: null },
  { id: "2", name: "patched", parent_id: "1", depth: 1, current: false, has_memory: true, quiesced: false, age_days: 0.5, expires_at: "2026-12-20T10:00:00Z" },
  { id: "3", name: "experiment", parent_id: "2", depth: 2, current: true, has_memory: null, quiesced: true, age_days: 0.01, expires_at: null },
  { id: "4", name: "branch", parent_id: "1", depth: 1, current: false, has_memory: false, quiesced: false, age_days: 1, expires_at: null },
];

test("an age reads as hours below a day and days above", () => {
  const { vmSnapshotAgeText } = load();
  assert.equal(vmSnapshotAgeText(0.01), "just now");
  assert.equal(vmSnapshotAgeText(0.5), "12 h old");
  assert.equal(vmSnapshotAgeText(1), "1 day old");
  assert.equal(vmSnapshotAgeText(9.2), "9 days old");
  assert.equal(vmSnapshotAgeText(undefined), "");
  assert.equal(vmSnapshotAgeText(-1), "");
});

test("the facts name current, memory, quiesce, age and expiry", () => {
  const { vmSnapshotFacts } = load();
  assert.deepEqual(vmSnapshotFacts(ROWS[0]), ["9 days old"]);
  assert.deepEqual(vmSnapshotFacts(ROWS[1]), ["with memory", "12 h old", "expires 2026-12-20 10:00:00 UTC"]);
  assert.deepEqual(vmSnapshotFacts(ROWS[2]), ["current", "quiesced", "just now"]);
});

test("the descendants of a snapshot are all that hang below it", () => {
  const { vmSnapshotDescendants } = load();
  assert.deepEqual(vmSnapshotDescendants(ROWS, "1").sort(), ["2", "3", "4"]);
  assert.deepEqual(vmSnapshotDescendants(ROWS, "2"), ["3"]);
  assert.deepEqual(vmSnapshotDescendants(ROWS, "3"), []);
});

test("the revert question says what is lost and where the VM ends up", () => {
  const { vmSnapshotRevertMessage } = load();
  const withMemory = vmSnapshotRevertMessage("VM1", ROWS[1]);
  assert.match(withMemory, /Revert "VM1" to "patched"\?/);
  assert.match(withMemory, /lost/);
  assert.match(withMemory, /ends up running/);
  assert.match(vmSnapshotRevertMessage("VM1", ROWS[0]), /ends up powered off/);
  assert.match(vmSnapshotRevertMessage("VM1", ROWS[2]), /depends on whether/);
});

test("the delete question asks about the children only when there are some", () => {
  const { vmSnapshotDeleteQuestion } = load();
  const single = vmSnapshotDeleteQuestion(ROWS, ROWS[2]);
  assert.equal(single.children, 0);
  assert.doesNotMatch(single.message, /child/);
  const withChildren = vmSnapshotDeleteQuestion(ROWS, ROWS[0]);
  assert.equal(withChildren.children, 3);
  assert.match(withChildren.message, /3 child snapshots/);
  assert.match(withChildren.message, /delete them too\?/);
  assert.match(vmSnapshotDeleteQuestion(ROWS, ROWS[1]).message, /1 child snapshot\. Keep it/);
});

test("the form: a name is required, memory and quiesce exclude each other, keep days is a whole number of 1 to 365", () => {
  const { vmSnapshotCreateBody } = load();
  assert.deepEqual(vmSnapshotCreateBody({ name: " before " }), {
    body: { name: "before", description: "", memory: false, quiesce: false, keep_days: null },
  });
  assert.match(vmSnapshotCreateBody({ name: "  " }).error, /needs a name/);
  assert.match(vmSnapshotCreateBody({ name: "x", memory: true, quiesce: true }).error, /can not be combined/);
  assert.equal(vmSnapshotCreateBody({ name: "x", keepDays: "14" }).body.keep_days, 14);
  assert.equal(vmSnapshotCreateBody({ name: "x", keepDays: "" }).body.keep_days, null);
  for (const bad of ["0", "366", "1.5", "abc", "-3"]) {
    assert.match(vmSnapshotCreateBody({ name: "x", keepDays: bad }).error, /from 1 to 365/, bad);
  }
  const full = vmSnapshotCreateBody({ name: "x", description: " d ", memory: true, keepDays: "2" }).body;
  assert.deepEqual(full, { name: "x", description: "d", memory: true, quiesce: false, keep_days: 2 });
});

test("the progress text names the action, the percentage and a wait for the lab", () => {
  const { vmSnapshotJobText } = load();
  assert.equal(vmSnapshotJobText({ kind: "create", label: "VM1: before", percent: 40, phase: "working" }), "Taking the snapshot VM1: before - 40%...");
  assert.match(vmSnapshotJobText({ kind: "revert", label: "VM1: x", phase: "queued" }), /waiting for another change/);
  assert.equal(vmSnapshotJobText({ kind: "group", label: "nightly", done: 2, total: 5 }), 'Snapshot "nightly": 2 of 5 VMs done');
});

test("the end of a job becomes lines: result, per-VM outcome, warnings", () => {
  const { vmSnapshotResultLines } = load();
  assert.deepEqual(
    vmSnapshotResultLines({ kind: "revert", status: "done", result: { node: "VM1", name: "good", power_state: "poweredOff" }, warnings: ["adapters differ"] }),
    ['VM1 was reverted to "good" and is now powered off.', "Note: adapters differ"],
  );
  assert.match(vmSnapshotResultLines({ kind: "revert", status: "done", result: { node: "VM1", name: "g", power_state: "poweredOn" } })[0], /now running/);
  assert.deepEqual(vmSnapshotResultLines({ kind: "create", status: "error", error: "no space left" }), ["Failed: no space left"]);
  const group = vmSnapshotResultLines({
    kind: "group", status: "done", label: "nightly", total: 3, result: { ok: 2, failed: 1 },
    results: [{ node: "A", status: "ok" }, { node: "B", status: "error", error: "no space left" }, { node: "C", status: "ok" }],
  });
  assert.deepEqual(group, ['Snapshot "nightly": 2 of 3 VMs done.', "A: ok", "B: failed - no space left", "C: ok"]);
  assert.match(vmSnapshotResultLines({ kind: "delete", status: "done", result: { node: "VM1", name: "a", removed: 3 } })[0], /together with 2 child/);
});

test("polling follows a job until it ends and reports every answer", async () => {
  const seen = [];
  const answers = [json(200, { status: "running", percent: 10 }), json(200, { status: "running", percent: 70 }), json(200, { status: "done", result: {} })];
  const { waitForVmSnapshotJob } = load(async (url) => {
    assert.equal(url, "/snapshot-jobs/abc");
    return answers.shift();
  });
  const last = await waitForVmSnapshotJob("abc", (job) => seen.push(job.status));
  assert.equal(last.status, "done");
  assert.deepEqual(seen, ["running", "running", "done"]);
});

test("polling gives the server's reason when the job cannot be read", async () => {
  const { waitForVmSnapshotJob } = load(async () => json(404, { detail: "no snapshot job 'abc'" }));
  await assert.rejects(waitForVmSnapshotJob("abc"), /no snapshot job 'abc'/);
});
