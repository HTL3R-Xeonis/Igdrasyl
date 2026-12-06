"use strict";

// Edit > Align / Distribute (edit-actions.js) and Export > Device List (CSV) (palette-and-screenshot.js). The page functions are cut
// out of the sources and run in a sandbox with stand-ins for the canvas.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function slice(file, from, until) {
  const text = fs.readFileSync(`app/static/${file}`, "utf8");
  const start = text.indexOf(from);
  assert.ok(start >= 0, `${from} not found in ${file}`);
  const end = text.indexOf(until, start);
  assert.ok(end >= 0, `${until} not found in ${file}`);
  return text.slice(start, end);
}

function alignment(nodes, selected) {
  const log = { committed: [], moved: [], messages: [] };
  const sandbox = {
    canvasLocked: false,
    nodesData: nodes,
    selectedNames: new Set(selected),
    moveNodeShape: (name) => log.moved.push(name),
    commitMove: (before, after) => log.committed.push([before, after]),
    setMenubarMessage: (text) => log.messages.push(text),
    document: { querySelectorAll: () => [] },
  };
  vm.createContext(sandbox);
  vm.runInContext(slice("edit-actions.js", "function alignedPositions", "function updateAlignMenu"), sandbox);
  return { sandbox, log };
}

const item = (name, x, y) => ({ name, x, y });

test("align left, right, top and bottom use the outermost coordinate", () => {
  const { sandbox } = alignment({}, []);
  const items = [item("A", 100, 50), item("B", 300, 200), item("C", 200, 120)];
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox.alignedPositions(items, "left"))), {
    B: { x: 100, y: 200 }, C: { x: 100, y: 120 },
  });
  assert.deepEqual(Object.keys(sandbox.alignedPositions(items, "right")).sort(), ["A", "C"]);
  assert.equal(sandbox.alignedPositions(items, "right").A.x, 300);
  assert.equal(sandbox.alignedPositions(items, "top").B.y, 50);
  assert.equal(sandbox.alignedPositions(items, "bottom").A.y, 200);
});

test("centre and middle use the middle of the occupied range", () => {
  const { sandbox } = alignment({}, []);
  const items = [item("A", 100, 50), item("B", 301, 200)];
  assert.equal(sandbox.alignedPositions(items, "hcenter").A.x, 201);
  assert.equal(sandbox.alignedPositions(items, "vmiddle").A.y, 125);
});

test("distribute keeps the outer nodes and spaces the others evenly in their order", () => {
  const { sandbox } = alignment({}, []);
  const items = [item("A", 0, 10), item("B", 50, 20), item("C", 300, 30), item("D", 400, 40)];
  const moved = sandbox.alignedPositions(items, "hdistribute");
  assert.deepEqual(Object.keys(moved).sort(), ["B", "C"]); // A and D stay where they are
  assert.equal(moved.B.x, 133);
  assert.equal(moved.B.y, 20); // the other axis is untouched
  assert.equal(moved.C.x, 267);
  assert.deepEqual(Object.keys(sandbox.alignedPositions(items, "vdistribute")), []); // 10,20,30,40 are already even
});

test("a selection that is already in line, or too small, moves nothing", () => {
  const { sandbox } = alignment({}, []);
  assert.deepEqual(Object.keys(sandbox.alignedPositions([item("A", 5, 1), item("B", 5, 9)], "left")), []);
  assert.deepEqual(Object.keys(sandbox.alignedPositions([item("A", 1, 1)], "left")), []);
  assert.deepEqual(Object.keys(sandbox.alignedPositions([item("A", 1, 1), item("B", 9, 9)], "hdistribute")), []);
  assert.deepEqual(Object.keys(sandbox.alignedPositions([item("A", 1, 1), item("B", 9, 9)], "diagonal")), []);
});

test("aligning the selection moves the shapes and commits one undoable move", () => {
  const nodes = { A: { x: 100, y: 10 }, B: { x: 300, y: 20 }, C: { x: 999, y: 30 } };
  const { sandbox, log } = alignment(nodes, ["A", "B"]);
  sandbox.alignSelection("right");
  assert.deepEqual(log.moved, ["A"]);
  assert.equal(nodes.A.x, 300);
  assert.equal(nodes.C.x, 999); // not selected
  assert.equal(log.committed.length, 1);
  const [before, after] = JSON.parse(JSON.stringify(log.committed[0]));
  assert.deepEqual(before, { A: { x: 100, y: 10 } });
  assert.deepEqual(after, { A: { x: 300, y: 10 } });
});

test("aligning something already aligned says so and saves nothing", () => {
  const { sandbox, log } = alignment({ A: { x: 5, y: 1 }, B: { x: 5, y: 2 } }, ["A", "B"]);
  sandbox.alignSelection("left");
  assert.equal(log.committed.length, 0);
  assert.match(log.messages[0], /already in line/);
});

test("a locked canvas is not rearranged", () => {
  const { sandbox, log } = alignment({ A: { x: 1, y: 1 }, B: { x: 9, y: 9 } }, ["A", "B"]);
  sandbox.canvasLocked = true;
  sandbox.alignSelection("left");
  assert.equal(log.committed.length, 0);
});

function csv() {
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(slice("palette-and-screenshot.js", "function csvCell", "function exportDeviceList"), sandbox);
  return sandbox;
}

test("the device list has a header, one row per node in natural name order and its links", () => {
  const { deviceListCsv } = csv();
  const text = deviceListCsv([
    { name: "R10", role: "ROUTER", image: "c7200", environment: "ON_GNS3", live: { status: "started" }, links: [] },
    {
      name: "R2", role: "ROUTER", image: "c7200", environment: "ON_GNS3", live: null,
      links: [{ interface: "gi0/0", peer: "SW1", peer_interface: "Fa0/1" }, { interface: "gi0/1", peer: "R10", peer_interface: "gi0/0" }],
    },
  ]);
  assert.deepEqual(text.split("\r\n"), [
    "Name,Role,Image,Environment,Status,Links",
    "R2,ROUTER,c7200,ON_GNS3,,gi0/0 -> SW1 (Fa0/1); gi0/1 -> R10 (gi0/0)",
    "R10,ROUTER,c7200,ON_GNS3,started,",
    "",
  ]);
});

test("cells with commas or quotes are quoted and formula starters are defused", () => {
  const { csvCell } = csv();
  assert.equal(csvCell('say "hi", ok'), '"say ""hi"", ok"');
  assert.equal(csvCell("=1+1"), "'=1+1");
  assert.equal(csvCell("-5"), "'-5");
  assert.equal(csvCell(null), "");
  assert.equal(csvCell("plain"), "plain");
});
