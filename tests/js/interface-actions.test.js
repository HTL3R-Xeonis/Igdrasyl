"use strict";

// "Add interface…" / "Remove interface…" in the popup of an ESXi VM (edit-actions.js): the entries only exist where they apply,
// the dialog proposes the next free eth<N>, the change runs as a server job and the guest-rescan hint follows an add to a
// running VM. The page functions are cut out of the sources and run in a sandbox with stand-ins for the dialogs.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function source(file) {
  return fs.readFileSync(`app/static/${file}`, "utf8");
}

function slice(file, from, until) {
  const text = source(file);
  const start = text.indexOf(from);
  assert.ok(start >= 0, `${from} not found in ${file}`);
  const end = until ? text.indexOf(until, start) : text.length;
  assert.ok(end >= 0, `${until} not found in ${file}`);
  return text.slice(start, end);
}

function load(overrides = {}) {
  const log = {
    alerts: [], confirms: [], prompts: [], dropdowns: [], busy: [], messages: [], cleared: 0, loaded: 0,
    warnings: [], requests: [], waited: [], shown: [],
  };
  const elements = {};
  const element = (id) => (elements[id] ||= { hidden: true, onclick: null });
  const sandbox = {
    designMode: false,
    nodesData: {},
    selectedName: null,
    document: { getElementById: element },
    showAlert: async (text, opts) => { log.alerts.push([text, opts]); },
    showConfirm: async (text, opts) => { log.confirms.push(["confirm", text, opts]); return true; },
    confirmDisruption: async (text, opts) => { log.confirms.push(["disruption", text, opts]); return true; },
    showTextPrompt: async (text, opts) => { log.prompts.push([text, opts]); return opts.defaultValue; },
    showInlineDropdown: async (options, opts) => { log.dropdowns.push([options, opts]); return opts.defaultValue; },
    setMenubarBusy: (text) => log.busy.push(text),
    setMenubarMessage: (text) => log.messages.push(text),
    clearMenubarStatus: () => { log.cleared += 1; },
    loadCanvas: async () => { log.loaded += 1; },
    showBuilderWarnings: async (lead, warnings) => { log.warnings.push([lead, warnings]); },
    showNodeActions: (name) => log.shown.push(name),
    waitForNodeJob: async (jobId, label, kind) => { log.waited.push([jobId, label, kind]); return { status: "done" }; },
    fetch: async (url, options) => { log.requests.push([url, options]); return { ok: true, status: 202, json: async () => ({ job_id: "j1" }) }; },
    responseReason: async (resp) => `HTTP ${resp.status}`,
    isUplinkImage: () => false,
    DISRUPTION_NOTE: "Running ESXi connections drop for a moment.",
    apiPath: (path) => path,
    ensureTemplatesLoaded: async () => ({ esxi: ["debian"], gns3_port_specs: {} }),
    computeGns3PortNames: () => [],
    Object, Array, Set, JSON, Promise, Error, String, encodeURIComponent,
    ...overrides,
  };
  const code = [
    slice("core.js", "const DEPLOY_GUARD_LIST_LIMIT", "// GET a JSON document"),
    slice("palette-and-screenshot.js", "const NODE_JOB_TEXT", "function formatElapsedSeconds"),
    slice("edit-actions.js", "const ESXI_MAX_ADAPTERS", "// The names Add Link can offer"),
    slice("edit-actions.js", "function computedInterfaceChoices(", "async function handleLinkModeClick("),
    slice("edit-actions.js", "// ---- Network interfaces without a link"),
  ].join("\n");
  vm.runInNewContext(
    code + `\nthis.api = { nextEsxiAdapterName, interfaceNameProblem, interfaceActionsApply, unlinkedInterfaces, removableInterfaces,
      interfaceRescanHint, refreshInterfaceButtons, addInterfaceToNode, removeInterfaceFromNode, changeInterface,
      showInterfaceRescanHint, nodeJobText, promptForInterface };`,
    sandbox,
  );
  return { api: sandbox.api, log, sandbox, elements, element };
}

const vmNode = (interfaces, status) => ({
  name: "PC6", environment: "ON_ESXI", interfaces, live: status ? { status } : undefined,
});

test("the next free eth<N> is proposed and ten adapters are the limit", () => {
  const { api } = load();
  assert.equal(api.nextEsxiAdapterName([]), "eth0");
  assert.equal(api.nextEsxiAdapterName(["eth0", "eth2"]), "eth1");
  assert.equal(api.nextEsxiAdapterName(Array.from({ length: 10 }, (_, i) => `eth${i}`)), null);
  assert.equal(api.nextEsxiAdapterName(["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]), null);
});

test("an interface name follows the Builder's rule and may not be taken", () => {
  const { api } = load();
  assert.equal(api.interfaceNameProblem("eth1", ["eth0"]), null);
  assert.equal(api.interfaceNameProblem("gi0/1", []), null); // free text, a '/' is allowed
  assert.equal(api.interfaceNameProblem("Ethernet 0", []), null);
  assert.equal(api.interfaceNameProblem("a".repeat(32), []), null);
  assert.match(api.interfaceNameProblem("", []), /must not be empty/);
  for (const bad of [" eth1", "eth1 ", "eth1\n"]) {
    assert.match(api.interfaceNameProblem(bad, []), /whitespace/, JSON.stringify(bad));
  }
  for (const bad of ["eth\u00001", "eth\t1", "eth\u00a01", "eth\u20281"]) {
    assert.match(api.interfaceNameProblem(bad, []), /printable/, JSON.stringify(bad));
  }
  assert.match(api.interfaceNameProblem("a".repeat(33), []), /longer than 32/);
  assert.match(api.interfaceNameProblem("ETH0", ["eth0"]), /already exists/);
  // '/' counts like '-': the Builder writes both into the same port group
  assert.match(api.interfaceNameProblem("gi0-1", ["gi0/1"]), /already exists/);
  assert.match(api.interfaceNameProblem("gi0/1", ["gi0-1"]), /already exists/);
});

test("the menu entries exist for an ESXi VM of the live lab only", () => {
  const world = load();
  const vmEntry = vmNode({ eth0: null });
  assert.equal(world.api.interfaceActionsApply(vmEntry), true);
  assert.equal(world.api.interfaceActionsApply({ environment: "ON_GNS3", interfaces: {} }), false);
  assert.equal(world.api.interfaceActionsApply(undefined), false);
  world.sandbox.designMode = true;
  assert.equal(world.api.interfaceActionsApply(vmEntry), false);
});

test("a GNS3 device gets no entry at all, a VM gets Add and Remove only when something can be removed", () => {
  const world = load();
  world.sandbox.nodesData = {
    R1: { name: "R1", environment: "ON_GNS3", interfaces: { "gi0/0": "SW1" } },
    PC6: vmNode({ eth0: "SW1" }),
    PC7: vmNode({ eth0: "SW1", eth1: null }),
  };
  world.api.refreshInterfaceButtons("R1");
  assert.equal(world.element("selected-add-if-btn").hidden, true);
  assert.equal(world.element("selected-remove-if-btn").hidden, true);

  world.api.refreshInterfaceButtons("PC6"); // every interface has a link
  assert.equal(world.element("selected-add-if-btn").hidden, false);
  assert.equal(world.element("selected-remove-if-btn").hidden, true);

  world.sandbox.nodesData.PC8 = vmNode({ eth0: null }); // its only interface: a VM keeps at least one adapter
  world.api.refreshInterfaceButtons("PC8");
  assert.equal(world.element("selected-add-if-btn").hidden, false);
  assert.equal(world.element("selected-remove-if-btn").hidden, true);

  world.api.refreshInterfaceButtons("PC7");
  assert.equal(world.element("selected-add-if-btn").hidden, false);
  assert.equal(world.element("selected-remove-if-btn").hidden, false);
});

test("only interfaces without a link can be removed, and never the only one of a VM", () => {
  const { api } = load();
  assert.deepEqual([...api.removableInterfaces(vmNode({ eth2: null, eth0: "SW1", eth1: null }))], ["eth1", "eth2"]);
  assert.deepEqual([...api.removableInterfaces(vmNode({ eth0: "SW1" }))], []);
  assert.deepEqual([...api.removableInterfaces(vmNode({ eth0: null }))], []);
  assert.deepEqual([...api.removableInterfaces(vmNode({ eth0: null, eth1: null }))], ["eth0", "eth1"]);
  assert.deepEqual([...api.removableInterfaces(undefined)], []);
  assert.deepEqual([...api.unlinkedInterfaces(vmNode({ eth0: null }))], ["eth0"]);
});

test("the rescan hint is for a running VM only and says what to do in the guest", () => {
  const { api } = load();
  for (const status of ["started", "poweredOn"]) {
    const hint = api.interfaceRescanHint("PC6", "eth1", status);
    assert.match(hint, /echo 1 > \/sys\/bus\/pci\/rescan/);
    assert.match(hint, /Windows and most Linux/);
    assert.match(hint, /no IP address/);
  }
  for (const status of ["stopped", "poweredOff", undefined, "none"]) {
    assert.equal(api.interfaceRescanHint("PC6", "eth1", status), null);
  }
});

test("adding proposes the next free eth<N>, confirms and follows the job", async () => {
  const world = load();
  world.sandbox.nodesData = { PC6: vmNode({ eth0: "SW1", eth1: null }, "poweredOn") };
  await world.api.addInterfaceToNode("PC6");

  assert.equal(world.log.prompts[0][1].defaultValue, "eth2");
  assert.equal(world.log.prompts[0][1].placeholder, undefined); // no example placeholders in inputs
  assert.equal(world.log.confirms.length, 1);
  assert.match(world.log.confirms[0][1], /Add interface "eth2" to "PC6"\?\n\nRunning ESXi connections drop for a moment\./);
  const [url, options] = world.log.requests[0];
  assert.equal(url, "/nodes/PC6/interfaces");
  assert.equal(options.method, "POST");
  assert.deepEqual(JSON.parse(options.body), { name: "eth2", background: true, confirm_full_deploy: false });
  assert.deepEqual(world.log.waited, [["j1", "PC6:eth2", "add_interface"]]);
  assert.equal(world.log.loaded, 1);
  assert.deepEqual(world.log.messages, ['Added interface "PC6:eth2".']);
  assert.match(world.log.busy[0], /Adding interface "PC6:eth2" \(deploying live/);
  // the VM runs: the hint about the guest follows
  assert.equal(world.log.alerts.length, 1);
  assert.match(world.log.alerts[0][0], /rescan/);
});

test("an add to a stopped VM shows no hint", async () => {
  const world = load();
  world.sandbox.nodesData = { PC6: vmNode({ eth0: null }, "poweredOff") };
  await world.api.addInterfaceToNode("PC6");
  assert.deepEqual(world.log.alerts, []);
  assert.equal(world.log.waited.length, 1);
});

test("the typed name is checked before anything is sent, and cancelling sends nothing", async () => {
  const world = load({ showTextPrompt: async () => "x\ty" });
  world.sandbox.nodesData = { PC6: vmNode({ eth0: null }) };
  await world.api.addInterfaceToNode("PC6");
  assert.match(world.log.alerts[0][0], /printable/);
  assert.deepEqual(world.log.requests, []);

  const cancelled = load({ showTextPrompt: async () => null });
  cancelled.sandbox.nodesData = { PC6: vmNode({ eth0: null }) };
  await cancelled.api.addInterfaceToNode("PC6");
  assert.deepEqual([cancelled.log.requests, cancelled.log.alerts], [[], []]);

  const declined = load({ confirmDisruption: async () => false });
  declined.sandbox.nodesData = { PC6: vmNode({ eth0: null }) };
  await declined.api.addInterfaceToNode("PC6");
  assert.deepEqual(declined.log.requests, []);
});

test("a VM with all ten adapters cannot get another one", async () => {
  const world = load();
  const full = Object.fromEntries(Array.from({ length: 10 }, (_, i) => [`eth${i}`, null]));
  world.sandbox.nodesData = { PC6: vmNode(full) };
  await world.api.addInterfaceToNode("PC6");
  assert.match(world.log.alerts[0][0], /at most 10 per VM/);
  assert.deepEqual(world.log.prompts, []);
  assert.deepEqual(world.log.requests, []);
});

test("a GNS3 device is not offered anything even when the function is called", async () => {
  const world = load();
  world.sandbox.nodesData = { R1: { name: "R1", environment: "ON_GNS3", interfaces: {} } };
  await world.api.addInterfaceToNode("R1");
  await world.api.removeInterfaceFromNode("R1", { x: 1, y: 2 });
  assert.deepEqual([world.log.prompts, world.log.requests, world.log.dropdowns], [[], [], []]);
});

test("a refused add shows the reason of the server", async () => {
  const world = load({
    fetch: async () => ({ ok: false, status: 400, json: async () => ({ detail: "VM1 already has 10 network adapters" }) }),
    responseReason: async (resp) => (await resp.json()).detail,
  });
  world.sandbox.nodesData = { PC6: vmNode({ eth0: null }) };
  await world.api.addInterfaceToNode("PC6");
  assert.match(world.log.alerts[0][0], /Failed to add interface "PC6:eth1": VM1 already has 10 network adapters/);
  assert.ok(world.log.cleared >= 1);
  assert.equal(world.log.loaded, 0);
});

test("a job that failed is shown with its reason and the canvas is not reloaded", async () => {
  const world = load({ waitForNodeJob: async () => { throw new Error("deploy failed"); } });
  world.sandbox.nodesData = { PC6: vmNode({ eth0: null }) };
  await world.api.addInterfaceToNode("PC6");
  assert.match(world.log.alerts[0][0], /Failed to add interface "PC6:eth1": deploy failed/);
  assert.equal(world.log.loaded, 0);
});

test("removing lists only interfaces without a link, always asks and follows the job", async () => {
  const world = load();
  world.sandbox.nodesData = { PC6: vmNode({ eth0: "SW1", eth1: null, eth2: null }) };
  await world.api.removeInterfaceFromNode("PC6", { x: 5, y: 6 });

  const [options, opts] = world.log.dropdowns[0];
  assert.deepEqual(options.map((entry) => entry.value), ["eth1", "eth2"]);
  assert.deepEqual(opts.anchor, { x: 5, y: 6 });
  assert.equal(world.log.confirms[0][0], "confirm"); // not skippable with the disruption setting
  assert.equal(world.log.confirms[0][2].danger, true);
  assert.match(world.log.confirms[0][1], /Remove interface "eth2" from "PC6"\? Its adapter is taken out of the VM\./);
  const [url, options2] = world.log.requests[0];
  assert.equal(url, "/nodes/PC6/interfaces/eth2?background=true");
  assert.equal(options2.method, "DELETE");
  assert.deepEqual(world.log.waited, [["j1", "PC6:eth2", "remove_interface"]]);
  assert.deepEqual(world.log.messages, ['Removed interface "PC6:eth2".']);
  assert.deepEqual(world.log.alerts, []); // no rescan hint for a removal
});

test("removing with nothing to remove says so and cancelling the choice sends nothing", async () => {
  const none = load();
  none.sandbox.nodesData = { PC6: vmNode({ eth0: "SW1" }) };
  await none.api.removeInterfaceFromNode("PC6", { x: 1, y: 1 });
  assert.match(none.log.alerts[0][0], /no interface that can be removed/);

  const only = load();
  only.sandbox.nodesData = { PC6: vmNode({ eth0: null }) };
  await only.api.removeInterfaceFromNode("PC6", { x: 1, y: 1 });
  assert.match(only.log.alerts[0][0], /keeps at least one adapter/);
  assert.deepEqual(only.log.dropdowns, []);

  const cancelled = load({ showInlineDropdown: async () => null });
  cancelled.sandbox.nodesData = { PC6: vmNode({ eth1: null }) };
  await cancelled.api.removeInterfaceFromNode("PC6", { x: 1, y: 1 });
  assert.deepEqual([cancelled.log.requests, cancelled.log.confirms], [[], []]);

  const declined = load({ showConfirm: async () => false });
  declined.sandbox.nodesData = { PC6: vmNode({ eth1: null }) };
  await declined.api.removeInterfaceFromNode("PC6", { x: 1, y: 1 });
  assert.deepEqual(declined.log.requests, []);
});

test("an interface name is encoded into the URL of a removal", async () => {
  const world = load();
  await world.api.changeInterface("remove_interface", "PC 6", "a b");
  assert.equal(world.log.requests[0][0], "/nodes/PC%206/interfaces/a%20b?background=true");
});

test("the status texts of the three job kinds name what is going on", () => {
  const { api } = load();
  assert.equal(api.nodeJobText("add_node").progress("PC1"), 'Adding "PC1"');
  assert.equal(api.nodeJobText("add_interface").progress("PC1:eth1"), 'Adding interface "PC1:eth1"');
  assert.equal(api.nodeJobText("remove_interface").progress("PC1:eth1"), 'Removing interface "PC1:eth1"');
  assert.equal(api.nodeJobText("something-new").progress("X"), 'Adding "X"'); // an unknown kind reads like the oldest one
});

// ---- the Link dialog treats an interface without a link as free ----

const loadPicker = load;

test("a live port list: an extra interface (no neighbour) is selectable, a linked one is not", async () => {
  const ports = [
    { name: "eth0", in_use: true },
    { name: "eth1", in_use: false },
  ];
  const world = loadPicker({
    fetch: async () => ({ ok: true, status: 200, json: async () => ports }),
  });
  world.sandbox.nodesData = { PC6: { ...vmNode({ eth0: "SW1", eth1: null }), image: "debian" } };
  await world.api.promptForInterface("PC6", { x: 0, y: 0 });
  const [options, opts] = world.log.dropdowns[0];
  const byValue = Object.fromEntries(options.map((o) => [o.value, o]));
  assert.equal(byValue.eth0.disabled, true);
  assert.equal(byValue.eth1.disabled, false);
  assert.equal(byValue.eth1.label, "eth1");
  assert.equal(opts.defaultValue, "eth1"); // the free extra interface comes first, not a new adapter
  assert.equal(byValue.eth2.label, "eth2 (new adapter)"); // eth0 and eth1 exist: the proposal skips both
});

test("a computed list (no live ports): an extra interface is free and not proposed again as a new adapter", async () => {
  const world = loadPicker({ fetch: async () => ({ ok: false, status: 404, json: async () => ({}) }) });
  world.sandbox.nodesData = { PC6: { ...vmNode({ eth0: "SW1", eth1: null }), image: "debian" } };
  await world.api.promptForInterface("PC6", { x: 0, y: 0 });
  const [options, opts] = world.log.dropdowns[0];
  const byValue = Object.fromEntries(options.map((o) => [o.value, o]));
  assert.equal(byValue.eth0.disabled, true);
  assert.equal(byValue.eth1.disabled, false);
  assert.equal(opts.defaultValue, "eth1");
  assert.equal(options.filter((o) => o.label.includes("(new adapter)")).map((o) => o.value).join(), "eth2");
});

// ---- the deploy guard (core.js: fetchWithDeployGuard) around an interface change ----
const guardRefusal = (names) => ({
  ok: false, status: 409,
  clone() { return this; },
  json: async () => ({ needs_confirmation: true, would_import: names, message: "m", shared_with: ["other.yml"] }),
});

test("an add that the deploy guard refuses asks, and repeats with confirm_full_deploy after Proceed", async () => {
  const answers = [guardRefusal(["PC1", "PC2"]), { ok: true, status: 202, json: async () => ({ job_id: "j1" }) }];
  const { api, log } = load({
    fetch: async (url, options) => { log.requests.push([url, options]); return answers.shift(); },
  });
  await api.changeInterface("add_interface", "PC6", "eth2");
  assert.equal(log.requests.length, 2);
  assert.equal(JSON.parse(log.requests[0][1].body).confirm_full_deploy, false);
  assert.equal(JSON.parse(log.requests[1][1].body).confirm_full_deploy, true);
  const [, text, options] = log.confirms.at(-1);
  assert.match(text, /This also imports 2 VMs on this host: PC1, PC2\./);
  assert.match(text, /other\.yml/);
  assert.equal(options.confirmLabel, "Proceed");
  assert.equal(options.cancelLabel, "Cancel");
  assert.deepEqual(log.waited, [["j1", "PC6:eth2", "add_interface"]]);
});

test("a removal that the deploy guard refuses repeats with ?confirm_full_deploy=true", async () => {
  const answers = [guardRefusal(["PC1"]), { ok: true, status: 202, json: async () => ({ job_id: "j2" }) }];
  const world = load({
    fetch: async (url, options) => { world.log.requests.push([url, options]); return answers.shift(); },
  });
  await world.api.changeInterface("remove_interface", "PC6", "eth1");
  assert.ok(!world.log.requests[0][0].includes("confirm_full_deploy"));
  assert.ok(world.log.requests[1][0].endsWith("?background=true&confirm_full_deploy=true"));
  assert.match(world.log.confirms.at(-1)[1], /imports 1 VM on this host: PC1\./);
});

test("Cancel on the deploy guard's question sends nothing more and changes nothing", async () => {
  const world = load({
    showConfirm: async () => false,
    fetch: async (url, options) => { world.log.requests.push([url, options]); return guardRefusal(["PC1"]); },
  });
  await world.api.changeInterface("add_interface", "PC6", "eth2");
  assert.equal(world.log.requests.length, 1);
  assert.equal(world.log.waited.length, 0);
  assert.equal(world.log.loaded, 0);
  assert.equal(world.log.alerts.length, 0);
  assert.ok(world.log.cleared >= 1);
});
