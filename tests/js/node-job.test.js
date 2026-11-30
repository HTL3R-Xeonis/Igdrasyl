"use strict";

// The page side of a live "Add node" that runs as a server job (palette-and-screenshot.js): polling it, showing its end,
// picking it up again after the page was left.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function slice(file, from, toSignature) {
  const source = fs.readFileSync(`app/static/${file}`, "utf8");
  const start = source.indexOf(from);
  assert.ok(start >= 0, `${from} not found in ${file}`);
  const signatureAt = source.indexOf(toSignature, start);
  assert.ok(signatureAt >= 0, `${toSignature} not found in ${file}`);
  return source.slice(start, source.indexOf("\n}\n", signatureAt) + 3);
}

function load(script) {
  const log = { busy: [], messages: [], alerts: [], cleared: 0, loaded: 0, warnings: [], acks: [], hints: [] };
  const sandbox = {
    setMenubarBusy: (text) => log.busy.push(text),
    setMenubarMessage: (text) => log.messages.push(text),
    clearMenubarStatus: () => { log.cleared += 1; },
    showAlert: async (text) => { log.alerts.push(text); },
    loadCanvas: async () => { log.loaded += 1; },
    showBuilderWarnings: async (lead, warnings) => { log.warnings.push([lead, warnings]); },
    pendingNodeNames: new Set(),
    showInterfaceRescanHint: async (node, name) => { log.hints.push([node, name]); },
    setTimeout: (fn) => { fn(); return 0; }, // no real waiting between polls
    Promise, Error, Math, String, Set,
    ...script,
  };
  const core = slice("core.js", "async function responseReason(", "async function responseReason(");
  const code = slice("palette-and-screenshot.js", "const watchedNodeJobs", "async function resumeRunningNodeJob(");
  vm.runInNewContext(
    core + "\n" + code + "\nthis.api = { waitForNodeJob, resumeRunningNodeJob, watchedNodeJobs, formatElapsedSeconds, nodeJobBusyText, nodeJobText };",
    sandbox,
  );
  return { api: sandbox.api, log, sandbox };
}

const json = (status, body) => ({ ok: status < 400, status, json: async () => body });

// answers in order per URL; a function answer is called, an Error is thrown (the network is gone)
function scripted(log, answers) {
  const queues = Object.fromEntries(Object.entries(answers).map(([url, list]) => [url, [...list]]));
  return async (url, options) => {
    if (options && options.method === "POST" && url.endsWith("/acknowledge")) {
      log.acks.push(url);
      return json(200, { ok: true });
    }
    const queue = queues[url];
    assert.ok(queue && queue.length, `unexpected request ${url}`);
    const next = queue.length > 1 ? queue.shift() : queue[0];
    if (next instanceof Error) throw next;
    return next;
  };
}

test("the elapsed time is shown as minutes and seconds", () => {
  const { api } = load({ fetch: async () => json(200, {}) });
  assert.equal(api.formatElapsedSeconds(0), "0:00");
  assert.equal(api.formatElapsedSeconds(75), "1:15");
  assert.equal(api.formatElapsedSeconds(undefined), "0:00");
});

test("waitForNodeJob follows the job until it is done and acknowledges its end", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/j1": [
      json(200, { status: "running", elapsed_seconds: 5 }),
      json(200, { status: "running", elapsed_seconds: 330 }),
      json(200, { status: "done", warnings: ["port corrected"] }),
    ],
  });
  const job = await world.api.waitForNodeJob("j1", "PC6");
  assert.equal(job.status, "done");
  assert.deepEqual(job.warnings, ["port corrected"]);
  assert.match(world.log.busy[0], /Adding "PC6" \(deploying live, 0:05/);
  assert.match(world.log.busy[1], /5:30/);
  assert.deepEqual(world.log.acks, ["/node-jobs/j1/acknowledge"]);
  assert.equal(world.api.watchedNodeJobs.size, 0);
});

test("a failed job throws the server's reason and is acknowledged", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/j2": [json(200, { status: "error", error: "Image not found", error_status: 400 })],
  });
  await assert.rejects(() => world.api.waitForNodeJob("j2", "PC6"), /Image not found/);
  assert.equal(world.log.acks.length, 1);
});

test("a job the server does not know any more says so and does not claim a result", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, { "/node-jobs/j3": [json(404, { detail: "no node job" })] });
  await assert.rejects(() => world.api.waitForNodeJob("j3", "PC6"), /probably restarted.*PC6/);
});

test("a few failed polls (a restarting backend) do not end the wait", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/j4": [new TypeError("Failed to fetch"), json(502, null), json(200, { status: "done" })],
  });
  const job = await world.api.waitForNodeJob("j4", "PC6");
  assert.equal(job.status, "done");
});

test("polls that keep failing end the wait with a reason that tells to reload", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, { "/node-jobs/j5": [new TypeError("Failed to fetch")] });
  await assert.rejects(() => world.api.waitForNodeJob("j5", "PC6"), /cannot be reached.*reload the page.*PC6/);
});

test("a returning page with no job does nothing", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, { "/node-jobs/unseen": [json(200, { jobs: [] })] });
  await world.api.resumeRunningNodeJob();
  assert.deepEqual([world.log.busy, world.log.messages, world.log.alerts], [[], [], []]);
  assert.equal(world.log.loaded, 0);
});

test("a returning page waits for the running job, then shows the node", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/unseen": [json(200, { jobs: [{ job_id: "j6", label: "PC6", status: "running", elapsed_seconds: 100 }] })],
    "/node-jobs/j6": [json(200, { status: "done" })],
  });
  await world.api.resumeRunningNodeJob();
  assert.match(world.log.busy[0], /Adding "PC6" \(deploying live, 1:40/);
  assert.equal(world.log.loaded, 1);
  assert.deepEqual(world.log.messages, ['Added "PC6".']);
  assert.equal(world.sandbox.pendingNodeNames.size, 0);
});

test("a job that failed while nobody looked is shown to the next page that opens", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/unseen": [json(200, { jobs: [{ job_id: "j7", label: "PC7", status: "error", error: "deploy failed", error_status: 502 }] })],
  });
  await world.api.resumeRunningNodeJob();
  assert.equal(world.log.alerts.length, 1);
  assert.match(world.log.alerts[0], /Failed to add node "PC7": deploy failed/);
  assert.equal(world.log.acks.length, 1);
  assert.equal(world.log.loaded, 0);
});

test("a job this page already follows is not followed twice", async () => {
  const world = load({});
  world.api.watchedNodeJobs.add("j8");
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/unseen": [json(200, { jobs: [{ job_id: "j8", label: "PC8", status: "running", elapsed_seconds: 1 }] })],
  });
  await world.api.resumeRunningNodeJob();
  assert.deepEqual(world.log.busy, []);
});

test("a job that waits behind another change is not called deploying", () => {
  const { api } = load({ fetch: async () => json(200, {}) });
  assert.match(api.nodeJobBusyText("PC9", { phase: "queued", elapsed_seconds: 65 }), /waiting for another change to the lab to finish, 1:05/);
  const deploying = api.nodeJobBusyText("PC9", { phase: "deploying", elapsed_seconds: 65 });
  assert.match(deploying, /deploying live, 1:05/);
  assert.doesNotMatch(deploying, /waiting/);
});

test("the status bar of a followed job follows its phase", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/j9": [
      json(200, { status: "running", phase: "queued", elapsed_seconds: 3 }),
      json(200, { status: "running", phase: "deploying", elapsed_seconds: 700 }),
      json(200, { status: "done" }),
    ],
  });
  await world.api.waitForNodeJob("j9", "PC9");
  assert.match(world.log.busy[0], /waiting for another change/);
  assert.match(world.log.busy[1], /deploying live, 11:40/);
});

test("a returning page follows every running job and shows all of their ends", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/unseen": [json(200, { jobs: [
      { job_id: "a1", label: "PC1", status: "running", phase: "deploying", elapsed_seconds: 100 },
      { job_id: "a2", label: "PC2", status: "running", phase: "queued", elapsed_seconds: 60 },
    ] })],
    "/node-jobs/a1": [json(200, { status: "running", phase: "deploying", elapsed_seconds: 110 }), json(200, { status: "done", warnings: ["port corrected"] })],
    "/node-jobs/a2": [json(200, { status: "running", phase: "queued", elapsed_seconds: 70 }), json(200, { status: "done" })],
  });
  await world.api.resumeRunningNodeJob();
  assert.ok(world.log.busy.some((text) => /Adding 2 nodes: "PC1" deploying .*; "PC2" waiting/.test(text)), world.log.busy.join(" | "));
  assert.equal(world.log.loaded, 1); // one reload for both
  assert.deepEqual(world.log.messages, ['Added "PC1", "PC2".']);
  assert.deepEqual(world.log.warnings.map((entry) => entry[0]), ['"PC1" was added, but', '"PC2" was added, but']);
  assert.equal(world.log.acks.length, 2);
  assert.equal(world.sandbox.pendingNodeNames.size, 0);
  assert.equal(world.api.watchedNodeJobs.size, 0);
});

test("one job that failed does not hide the other one that was added", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/unseen": [json(200, { jobs: [
      { job_id: "b1", label: "PC1", status: "error", error: "Image not found", error_status: 400 },
      { job_id: "b2", label: "PC2", status: "done", warnings: [] },
    ] })],
  });
  await world.api.resumeRunningNodeJob();
  assert.equal(world.log.alerts.length, 1);
  assert.match(world.log.alerts[0], /Failed to add node "PC1": Image not found/);
  assert.deepEqual(world.log.messages, ['Added "PC2".']);
  assert.equal(world.log.loaded, 1);
  assert.equal(world.log.acks.length, 2);
});

test("with only failures the status is cleared and the canvas is not reloaded for nothing", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/unseen": [json(200, { jobs: [{ job_id: "c1", label: "PC1", status: "error", error: "boom", error_status: 502 }] })],
  });
  await world.api.resumeRunningNodeJob();
  assert.equal(world.log.loaded, 0);
  assert.ok(world.log.cleared >= 1);
});

// ---- the same jobs for an interface of an ESXi VM (kinds add_interface / remove_interface) ----

test("the status bar names an interface job by what it does", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/i1": [
      json(200, { status: "running", kind: "add_interface", phase: "queued", elapsed_seconds: 3 }),
      json(200, { status: "running", kind: "add_interface", phase: "deploying", elapsed_seconds: 70 }),
      json(200, { status: "done" }),
    ],
  });
  await world.api.waitForNodeJob("i1", "PC6:eth1", "add_interface");
  assert.match(world.log.busy[0], /^Adding interface "PC6:eth1" \(waiting for another change/);
  assert.match(world.log.busy[1], /^Adding interface "PC6:eth1" \(deploying live, 1:10/);
  const removal = load({});
  assert.match(removal.api.nodeJobBusyText("PC6:eth1", { phase: "deploying", elapsed_seconds: 5 }, "remove_interface"), /^Removing interface "PC6:eth1"/);
  // without the kind it falls back to what the job itself says, and then to the oldest kind
  assert.match(removal.api.nodeJobBusyText("PC6:eth1", { phase: "deploying", kind: "remove_interface", elapsed_seconds: 5 }), /^Removing interface/);
  assert.match(removal.api.nodeJobBusyText("PC9", { phase: "deploying", elapsed_seconds: 5 }), /^Adding "PC9"/);
});

test("a lost interface job says which change it may still have made", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, { "/node-jobs/i2": [json(404, { detail: "no node job" })] });
  await assert.rejects(() => world.api.waitForNodeJob("i2", "PC6:eth1", "remove_interface"), /probably restarted.*interface "PC6:eth1" was removed/);
});

test("a node job and an interface job running together are told apart in the status bar", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/unseen": [json(200, { jobs: [
      { job_id: "m1", kind: "add_node", label: "PC1", status: "running", phase: "deploying", elapsed_seconds: 100 },
      { job_id: "m2", kind: "add_interface", label: "PC6:eth1", node: "PC6", interface: "eth1", status: "running", phase: "queued", elapsed_seconds: 60 },
    ] })],
    "/node-jobs/m1": [json(200, { status: "running", kind: "add_node", phase: "deploying", elapsed_seconds: 110 }), json(200, { status: "done" })],
    "/node-jobs/m2": [json(200, { status: "running", kind: "add_interface", phase: "queued", elapsed_seconds: 70 }), json(200, { status: "done", node: "PC6", interface: "eth1" })],
  });
  await world.api.resumeRunningNodeJob();
  assert.ok(
    world.log.busy.some((text) => /^2 changes to the lab: add node "PC1" deploying .*; add interface "PC6:eth1" waiting/.test(text)),
    world.log.busy.join(" | "),
  );
  assert.equal(world.log.loaded, 1);
  assert.deepEqual(world.log.messages, ['Added "PC1". Added interface "PC6:eth1".']);
  assert.deepEqual(world.log.warnings.map((entry) => entry[0]), ['"PC1" was added, but', 'Interface "PC6:eth1" was added, but']);
  assert.deepEqual(world.log.hints, [["PC6", "eth1"]]); // the guest hint is for the interface add only
  assert.equal(world.sandbox.pendingNodeNames.size, 0); // an interface label is never a node name
});

test("only a node job reserves its name on the canvas while it is followed", async () => {
  const world = load({});
  let seen = null;
  world.sandbox.fetch = async (url, options) => {
    if (url === "/node-jobs/unseen") {
      return json(200, { jobs: [{ job_id: "n1", kind: "remove_interface", label: "PC6:eth1", node: "PC6", interface: "eth1", status: "running", elapsed_seconds: 1 }] });
    }
    if (options && options.method === "POST") return json(200, { ok: true });
    seen = [...world.sandbox.pendingNodeNames];
    return json(200, { status: "done" });
  };
  await world.api.resumeRunningNodeJob();
  assert.deepEqual(seen, []);
  assert.deepEqual(world.log.messages, ['Removed interface "PC6:eth1".']);
  assert.deepEqual(world.log.hints, []);
});

test("an interface job that failed while nobody looked is shown with what it was", async () => {
  const world = load({});
  world.sandbox.fetch = scripted(world.log, {
    "/node-jobs/unseen": [json(200, { jobs: [
      { job_id: "f1", kind: "add_interface", label: "PC6:eth1", status: "error", error: "VM is locked", error_status: 502 },
      { job_id: "f2", kind: "remove_interface", label: "PC6:eth2", status: "error", error: "still linked", error_status: 400 },
    ] })],
  });
  await world.api.resumeRunningNodeJob();
  assert.match(world.log.alerts[0], /Failed to add interface "PC6:eth1": VM is locked/);
  assert.match(world.log.alerts[1], /Failed to remove interface "PC6:eth2": still linked/);
  assert.equal(world.log.loaded, 0);
  assert.deepEqual(world.log.hints, []);
});
