"use strict";

// The helpers that keep a refused or failed request from passing as success (core.js) and the link-condition reader.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function extract(file, signature) {
  const source = fs.readFileSync(`app/static/${file}`, "utf8");
  const start = source.indexOf(signature);
  assert.ok(start >= 0, `${signature} not found in ${file}`);
  return source.slice(start, source.indexOf("\n}\n", start) + 3);
}

function load(file, signatures, context) {
  const code = signatures.map((signature) => extract(file, signature)).join("\n");
  const messages = [];
  const sandbox = { setMenubarMessage: (text, opts) => messages.push([text, opts]), ...context };
  vm.runInNewContext(code + "\nthis.api = { responseReason, saveJson, fetchJsonOrWarn };", sandbox);
  return { api: sandbox.api, messages };
}

const jsonResponse = (status, body) => ({ ok: status < 400, status, json: async () => body });
const coreFunctions = ["async function responseReason(", "async function fetchJsonOrWarn(", "async function saveJson("];

test("responseReason prefers the server's detail and falls back to the status", async () => {
  const { api } = load("core.js", coreFunctions, {});
  assert.equal(await api.responseReason(jsonResponse(409, { detail: "node exists" })), "node exists");
  assert.equal(await api.responseReason(jsonResponse(422, { detail: [{ msg: "bad a" }, { msg: "bad b" }] })), "bad a; bad b");
  assert.equal(await api.responseReason({ ok: false, status: 500, json: async () => { throw new SyntaxError("html"); } }), "HTTP 500");
  // the gateway answers an unreachable backend in plain text ("Upstream unreachable: ..."): say what that means
  const gateway = await api.responseReason({ ok: false, status: 502, json: async () => { throw new SyntaxError("Unexpected token 'U'"); } });
  assert.match(gateway, /^HTTP 502: the backend could not be reached/);
  assert.doesNotMatch(gateway, /SyntaxError|Unexpected token|Upstream/);
  // a backend that is slow (not down) is a 504 and must not be called unreachable: the action may still be running
  const slow = await api.responseReason({ ok: false, status: 504, json: async () => { throw new SyntaxError("Unexpected token 'U'"); } });
  assert.match(slow, /^HTTP 504: the backend did not answer in time/);
  assert.match(slow, /still be running/);
  assert.doesNotMatch(slow, /could not be reached/);
});

test("saveJson says why a save was refused, and when the server cannot be reached", async () => {
  const refused = load("core.js", coreFunctions, { fetch: async () => jsonResponse(403, { detail: "read-only account" }) });
  assert.equal(await refused.api.saveJson("the drawings", "/drawings", { drawings: [] }), false);
  assert.match(refused.messages[0][0], /Could not save the drawings: read-only account/);
  assert.equal(refused.messages[0][1].error, true);

  const down = load("core.js", coreFunctions, { fetch: async () => { throw new TypeError("Failed to fetch"); } });
  assert.equal(await down.api.saveJson("the labels", "/labels", {}), false);
  assert.match(down.messages[0][0], /Could not save the labels: Failed to fetch/);

  const saved = load("core.js", coreFunctions, { fetch: async () => jsonResponse(200, {}) });
  assert.equal(await saved.api.saveJson("x", "/x", {}), true);
  assert.equal(saved.messages.length, 0);
});

test("fetchJsonOrWarn reports a failed read and hands back the fallback marked as failed", async () => {
  const failed = load("core.js", coreFunctions, { fetch: async () => jsonResponse(503, { detail: "GNS3 unreachable" }) });
  const result = await failed.api.fetchJsonOrWarn("the live links", "/links", []);
  assert.equal(JSON.stringify(result), JSON.stringify({ ok: false, data: [] }));
  assert.match(failed.messages[0][0], /Could not load the live links: GNS3 unreachable/);

  const fine = load("core.js", coreFunctions, { fetch: async () => jsonResponse(200, [1]) });
  assert.equal(JSON.stringify(await fine.api.fetchJsonOrWarn("x", "/x", [])), JSON.stringify({ ok: true, data: [1] }));
  assert.equal(fine.messages.length, 0);
});

test("a link condition is a whole number inside the field's range, never a silent zero", () => {
  const code = extract("link-actions-and-capture.js", "function readLinkCondition(");
  const field = (value, badInput = false) => ({
    value, min: "0", max: "100", validity: { badInput },
    parentElement: { firstChild: { textContent: "Packet loss (%)" } },
  });
  const read = (input) => {
    const sandbox = { document: { getElementById: () => input } };
    vm.runInNewContext(code + "\nthis.result = readLinkCondition('lo-loss');", sandbox);
    return sandbox.result;
  };
  assert.equal(read(field("")), 0);
  assert.equal(read(field("25")), 25);
  assert.throws(() => read(field("101")), /Packet loss \(%\) must be a whole number from 0 to 100/);
  assert.throws(() => read(field("1.5")), /whole number/);
  assert.throws(() => read(field("", true)), /is not a number/);
});
