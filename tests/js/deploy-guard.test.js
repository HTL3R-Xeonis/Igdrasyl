"use strict";

// The pure page functions of the shared-project notice and the deploy guard (core.js).
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function load(overrides = {}) {
  const source = fs.readFileSync("app/static/core.js", "utf8");
  const start = source.indexOf("// ---- Projects shared between hosts");
  const end = source.indexOf("// GET a JSON document");
  assert.ok(start >= 0 && end > start, "the guard block is missing from core.js");
  const log = { confirms: [], wraps: 0 };
  const sandbox = {
    showConfirm: async (text, options) => { log.confirms.push([text, options]); return true; },
    Array, Promise, String,
    ...overrides,
  };
  vm.runInNewContext(
    `${source.slice(start, end)}\nthis.api = { sharedProjectNotice, sharedProjectHint, deployGuardAnswer, deployGuardText, fetchWithDeployGuard };`,
    sandbox,
  );
  return { api: sandbox.api, log };
}

const answer = (status, body) => ({
  ok: status < 400, status,
  clone() { return this; },
  json: async () => { if (body === undefined) throw new SyntaxError("not json"); return body; },
});

test("the shared-project notice names the hosts and is empty for a project nobody else uses", () => {
  const { api } = load();
  assert.equal(api.sharedProjectNotice([]), "");
  assert.equal(api.sharedProjectNotice(undefined), "");
  assert.equal(
    api.sharedProjectNotice(["a.yml", "b.yml"]),
    "This project is also selected for host(s) a.yml, b.yml. They share one topology file: a change made here changes it for "
    + "them too, and deploying it here imports every VM of it that this host does not have.",
  );
  assert.equal(api.sharedProjectHint([]), "");
  assert.equal(api.sharedProjectHint(["a.yml"]), "Shared project: also selected for a.yml");
});

test("only the guard's own 409 is recognised", async () => {
  const { api } = load();
  assert.equal(await api.deployGuardAnswer(answer(200, {})), null);
  assert.equal(await api.deployGuardAnswer(answer(409, { detail: "busy" })), null);
  assert.equal(await api.deployGuardAnswer(answer(409, undefined)), null); // a proxy's plain text
  assert.equal(await api.deployGuardAnswer(null), null);
  const body = { needs_confirmation: true, would_import: ["PC1"] };
  assert.deepEqual(await api.deployGuardAnswer(answer(409, body)), body);
});

test("the dialog text lists the VMs, counts them and shortens a long list", () => {
  const { api } = load();
  assert.match(api.deployGuardText({ would_import: ["PC1"] }), /^This also imports 1 VM on this host: PC1\./);
  assert.match(api.deployGuardText({ would_import: ["A", "B", "C"] }), /^This also imports 3 VMs on this host: A, B, C\./);
  const many = Array.from({ length: 15 }, (_, i) => `N${i}`);
  const text = api.deployGuardText({ would_import: many });
  assert.match(text, /imports 15 VMs on this host: N0, .*N11, and 3 more\./);
  assert.ok(!text.includes("N12"));
  assert.ok(!api.deployGuardText({ would_import: ["A"] }).includes("also selected for"));
  assert.match(api.deployGuardText({ would_import: ["A"], shared_with: ["x.yml", "y.yml"] }), /also selected for host\(s\) x\.yml, y\.yml\./);
});

test("an ordinary answer passes untouched, a refusal asks once and repeats with the flag", async () => {
  const { api, log } = load();
  const sent = [];
  const fine = answer(200, {});
  assert.equal(await api.fetchWithDeployGuard(async (flag) => { sent.push(flag); return fine; }), fine);
  assert.deepEqual(sent, [false]);
  assert.equal(log.confirms.length, 0);

  const other = answer(409, { detail: "taken" });
  assert.equal(await api.fetchWithDeployGuard(async () => other), other);

  const flags = [];
  const final = answer(202, {});
  const result = await api.fetchWithDeployGuard(async (flag) => {
    flags.push(flag);
    return flag ? final : answer(409, { needs_confirmation: true, would_import: ["PC1"] });
  });
  assert.equal(result, final);
  assert.deepEqual(flags, [false, true]);
  assert.equal(log.confirms.length, 1);
  assert.equal(log.confirms[0][1].confirmLabel, "Proceed");
  assert.equal(log.confirms[0][1].cancelLabel, "Cancel");
});

test("Cancel resolves null and sends no second request; the wrapper puts a dialog aside", async () => {
  let wrapped = 0;
  const { api } = load({ showConfirm: async () => false });
  const flags = [];
  const result = await api.fetchWithDeployGuard(
    async (flag) => { flags.push(flag); return answer(409, { needs_confirmation: true, would_import: ["PC1"] }); },
    async (ask) => { wrapped += 1; return ask(); },
  );
  assert.equal(result, null);
  assert.deepEqual(flags, [false]);
  assert.equal(wrapped, 1);
});
